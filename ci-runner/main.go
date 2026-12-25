// Command ci-runner takes GitHub Actions jobs for a pool: one throwaway machine for each job.
//
//	ci-runner config.json
package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"os"
	"os/signal"
	"path/filepath"
	"regexp"
	"sync"
	"syscall"
	"time"

	"github.com/actions/scaleset"
)

// Config is the listener's one file. It names key and token files and holds no secret itself.
type Config struct {
	Account
	Group  string `json:"runner_group"`
	Socket string `json:"socket"` // the compute service's
	Pool   string `json:"pool"`
	State  string `json:"state"` // a private directory; a runner's one-use config is kept here until its job starts
	Sets   []Set  `json:"sets"`
}

// Set is one machine size, under the name that workflows write in runs-on.
type Set struct {
	Name  string `json:"name"`
	Most  int    `json:"most"`         // jobs at once
	Group string `json:"runner_group"` // instead of the config's
	Shape
}

// A runner's name is this and 13 more characters, and GitHub allows 64.
var setName = regexp.MustCompile(`^[a-z0-9][a-z0-9-]{0,49}$`)

func readConfig(path string) (Config, error) {
	config := Config{Group: "default"}
	file, err := os.Open(path)
	if err != nil {
		return config, err
	}
	defer file.Close()
	reader := json.NewDecoder(file)
	reader.DisallowUnknownFields()
	if err := reader.Decode(&config); err != nil {
		return config, fmt.Errorf("read %s: %w", path, err)
	}
	app := config.ClientID != "" && config.InstallationID != 0 && config.KeyFile != ""
	if config.URL == "" || app == (config.TokenFile != "") {
		return config, errors.New("the config needs github_url, and either token_file or all three app_ settings")
	}
	if config.Socket == "" || config.Pool == "" || config.State == "" || len(config.Sets) == 0 {
		return config, errors.New("the config needs socket, pool, state and sets")
	}
	names := map[string]bool{}
	for at := range config.Sets {
		set := &config.Sets[at]
		if set.Group == "" {
			set.Group = config.Group
		}
		if !setName.MatchString(set.Name) || names[set.Name] {
			return config, fmt.Errorf("set name %q is not usable, or is used twice", set.Name)
		}
		names[set.Name] = true
		if set.Most < 1 || set.CPUs < 1 || set.MemoryGB < 1 || set.DiskGB < 1 {
			return config, fmt.Errorf("set %s needs most, cpus, memory_gb and disk_gb", set.Name)
		}
	}
	return config, nil
}

func run(ctx context.Context, config Config, log *slog.Logger) error {
	if err := os.MkdirAll(config.State, 0o700); err != nil {
		return err
	}
	if info, err := os.Stat(config.State); err != nil || info.Mode().Perm()&0o077 != 0 {
		return fmt.Errorf("the state directory %s must be private to this user", config.State)
	}
	lock, err := os.OpenFile(filepath.Join(config.State, "lock"), os.O_CREATE|os.O_RDWR, 0o600)
	if err != nil {
		return err
	}
	defer lock.Close()
	if err := syscall.Flock(int(lock.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		return fmt.Errorf("another listener uses %s: %w", config.State, err)
	}
	client, auth, err := config.connect()
	if err != nil {
		return err
	}
	reruns := &Reruns{API: config.api(), Auth: auth, Log: log, Wait: time.Minute}

	scalers := map[string]*Scaler{}
	for _, set := range config.Sets {
		path := filepath.Join(config.State, set.Name+".json")
		state, err := load(path, set.Name)
		if err != nil {
			return fmt.Errorf("read %s: %w", path, err)
		}
		scalers[set.Name] = &Scaler{
			Compute: newPool(config.Pool, config.Socket, set.Shape), Path: path, Most: set.Most,
			Log: log.With("set", set.Name), Now: time.Now, Ended: reruns.Ended, state: state,
		}
	}
	var work sync.WaitGroup
	for _, set := range config.Sets {
		work.Go(func() { serve(ctx, client, set, scalers[set.Name]) })
	}
	work.Wait()
	return nil
}

// serve runs one scale set until ctx ends.
func serve(ctx context.Context, client *scaleset.Client, set Set, scaler *Scaler) {
	fleet, err := openFleet(ctx, client, set.Group, set.Name)
	for err != nil {
		scaler.Log.Warn("could not open the scale set; trying again", "why", err)
		if sleep(ctx, 30*time.Second); ctx.Err() != nil {
			return
		}
		fleet, err = openFleet(ctx, client, set.Group, set.Name)
	}
	scaler.Runners = fleet
	var work sync.WaitGroup
	for _, now := range []phase{waiting, reporting, holding, ending} {
		work.Go(func() {
			for ctx.Err() == nil {
				scaler.Tick(ctx, now)
				sleep(ctx, 5*time.Second)
			}
		})
	}
	fleet.listen(ctx, scaler, scaler.Log)
	work.Wait()
}

func main() {
	log := slog.New(slog.NewJSONHandler(os.Stderr, nil))
	if len(os.Args) != 2 {
		log.Error("usage: ci-runner config.json")
		os.Exit(2)
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	config, err := readConfig(os.Args[1])
	if err == nil {
		err = run(ctx, config, log)
	}
	if err != nil {
		log.Error("stopped", "why", err)
		os.Exit(1)
	}
}
