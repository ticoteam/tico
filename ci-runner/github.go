package main

import (
	"context"
	"crypto/x509"
	"encoding/json"
	"encoding/pem"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"net/url"
	"os"
	"strings"
	"sync"
	"time"

	"github.com/actions/scaleset"
	"github.com/actions/scaleset/listener"
)

// Account is how the listener signs in to GitHub: as a GitHub App, or with a token.
type Account struct {
	URL            string `json:"github_url"` // the organization or the one repository whose jobs it takes
	TokenFile      string `json:"token_file"`
	ClientID       string `json:"app_client_id"`
	InstallationID int64  `json:"app_installation_id"`
	KeyFile        string `json:"app_key_file"`
}

var system = scaleset.SystemInfo{System: "tico-ci-runner", Subsystem: "listener"}

// connect gives a client for scale sets, and tokens for the REST API.
func (a Account) connect(web *http.Client) (*scaleset.Client, func(context.Context) (string, error), error) {
	if a.TokenFile != "" {
		data, err := os.ReadFile(a.TokenFile)
		if err != nil {
			return nil, nil, err
		}
		token := strings.TrimSpace(string(data))
		client, err := scaleset.NewClientWithPersonalAccessToken(scaleset.NewClientWithPersonalAccessTokenConfig{
			GitHubConfigURL: a.URL, PersonalAccessToken: token, SystemInfo: system,
		})
		return client, func(context.Context) (string, error) { return token, nil }, err
	}
	data, err := os.ReadFile(a.KeyFile)
	if err != nil {
		return nil, nil, err
	}
	block, _ := pem.Decode(data)
	if block == nil {
		return nil, nil, errors.New("the GitHub App's key file is not PEM")
	}
	key, err := x509.ParsePKCS1PrivateKey(block.Bytes)
	if err != nil {
		return nil, nil, errors.New("the GitHub App's key file is not a GitHub key")
	}
	jwt := &scaleset.SignerJWTProvider{ClientID: a.ClientID, Signer: key}
	client, err := scaleset.NewClientWithJWTProvider(scaleset.ClientWithJWTProviderConfig{
		GitHubConfigURL: a.URL, InstallationID: a.InstallationID, SystemInfo: system,
	}, jwt)
	tokens := &appTokens{api: apiURL(a.URL), installation: a.InstallationID, jwt: jwt, http: web}
	return client, tokens.get, err
}

func apiURL(github string) string {
	at, err := url.Parse(github)
	if err != nil || at.Host == "github.com" || at.Host == "www.github.com" {
		return "https://api.github.com"
	}
	return at.Scheme + "://" + at.Host + "/api/v3"
}

// appTokens keeps one installation token until shortly before it ends; GitHub's last an hour.
type appTokens struct {
	api          string
	installation int64
	jwt          scaleset.JWTProvider
	http         *http.Client

	mu    sync.Mutex
	token string
	ends  time.Time
}

func (t *appTokens) get(ctx context.Context) (string, error) {
	t.mu.Lock()
	defer t.mu.Unlock()
	if time.Until(t.ends) > 5*time.Minute {
		return t.token, nil
	}
	signed, err := t.jwt.Token(ctx)
	if err != nil {
		return "", err
	}
	where := fmt.Sprintf("%s/app/installations/%d/access_tokens", t.api, t.installation)
	request, err := http.NewRequestWithContext(ctx, http.MethodPost, where, nil)
	if err != nil {
		return "", err
	}
	request.Header.Set("Authorization", "Bearer "+signed)
	request.Header.Set("Accept", "application/vnd.github+json")
	response, err := t.http.Do(request)
	if err != nil {
		return "", err
	}
	defer response.Body.Close()
	if response.StatusCode != http.StatusCreated {
		return "", fmt.Errorf("GitHub answered %d to the app's sign-in", response.StatusCode)
	}
	var answer struct {
		Token     string    `json:"token"`
		ExpiresAt time.Time `json:"expires_at"`
	}
	if err := json.NewDecoder(response.Body).Decode(&answer); err != nil {
		return "", err
	}
	t.token, t.ends = answer.Token, answer.ExpiresAt
	return t.token, nil
}

// Fleet is one scale set at GitHub: the runners of one size.
type Fleet struct {
	client *scaleset.Client
	id     int
}

// openFleet finds the scale set by name, or makes it. Its name is what a workflow writes in runs-on.
func openFleet(ctx context.Context, client *scaleset.Client, group, name string) (*Fleet, error) {
	in, err := client.GetRunnerGroupByName(ctx, group)
	if err != nil {
		return nil, fmt.Errorf("find the runner group: %w", err)
	}
	set, err := client.GetRunnerScaleSet(ctx, in.ID, name)
	if err == nil && set == nil {
		set, err = client.CreateRunnerScaleSet(ctx, &scaleset.RunnerScaleSet{
			Name: name, RunnerGroupID: in.ID,
			// A machine lives for one job, so an update would only delay it. The image brings new versions.
			RunnerSetting: scaleset.RunnerSetting{DisableUpdate: true},
		})
	}
	if err != nil {
		return nil, fmt.Errorf("open the scale set: %w", err)
	}
	return &Fleet{client: client, id: set.ID}, nil
}

func (f *Fleet) Register(ctx context.Context, name string) (int64, string, error) {
	made, err := f.client.GenerateJitRunnerConfig(ctx, &scaleset.RunnerScaleSetJitRunnerSetting{Name: name, WorkFolder: "_work"}, f.id)
	if errors.Is(err, scaleset.RunnerExistsError) {
		return 0, "", errNameUsed
	}
	if err != nil {
		return 0, "", err
	}
	if made == nil || made.Runner == nil || made.EncodedJITConfig == "" {
		return 0, "", errors.New("GitHub registered a runner without a config")
	}
	return int64(made.Runner.ID), made.EncodedJITConfig, nil
}

func (f *Fleet) Remove(ctx context.Context, id int64) error {
	err := f.client.RemoveRunner(ctx, id)
	switch {
	case errors.Is(err, scaleset.JobStillRunningError):
		return errHasJob
	case errors.Is(err, scaleset.RunnerNotFoundError), errors.Is(err, scaleset.NotFoundError):
		return nil
	default:
		return err
	}
}

// listen takes messages until ctx ends. A broken session is opened again, and GitHub resends what was not acknowledged.
func (f *Fleet) listen(ctx context.Context, scaler *Scaler, most int, log *slog.Logger) {
	host, _ := os.Hostname()
	for ctx.Err() == nil {
		err := func() error {
			session, err := f.client.MessageSessionClient(ctx, f.id, host)
			if err != nil {
				return err
			}
			defer func() {
				closing, done := context.WithTimeout(context.WithoutCancel(ctx), 10*time.Second)
				defer done()
				_ = session.Close(closing)
			}()
			jobs, err := listener.New(session, listener.Config{ScaleSetID: f.id, MaxRunners: most})
			if err != nil {
				return err
			}
			log.Info("listening for jobs")
			return jobs.Run(ctx, handler(func(ctx context.Context, message *scaleset.RunnerScaleSetMessage) error {
				return scaler.Scale(ctx, session, message)
			}))
		}()
		if ctx.Err() == nil {
			log.Warn("lost GitHub's messages; connecting again", "why", err)
			sleep(ctx, 10*time.Second)
		}
	}
}

type handler func(context.Context, *scaleset.RunnerScaleSetMessage) error

func (h handler) Scale(ctx context.Context, message *scaleset.RunnerScaleSetMessage) error {
	return h(ctx, message)
}

func sleep(ctx context.Context, long time.Duration) {
	select {
	case <-ctx.Done():
	case <-time.After(long):
	}
}
