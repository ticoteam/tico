use super::*;

#[test]
fn the_screen_after_a_code_is_logged_without_its_link_code_or_token() {
    let raw = "\x1b[2GSelect\x1b[9Gan\x1b[12Gorganization\r\n\x1b]8;;https://claude.com/cai/oauth/authorize?code=true\x07link\x1b]8;;\x07 \
               https://claude.com/x?state=abc \r\nsecretcode12345\r\nsk-ant-oat01-abcdefghijklmnopqrstuvwxyz0123456789\r\n> Acme\r\n";
    let digest = screen_digest(raw, "secretcode12345");
    assert!(digest.contains("Select an organization"), "{digest}");
    assert!(digest.contains("> Acme"), "{digest}");
    for leak in [
        "secretcode12345",
        "sk-ant-oat01",
        "abcdefghijklmnop",
        "https://",
        "state=abc",
    ] {
        assert!(!digest.contains(leak), "{leak} in {digest}");
    }
    let long = "word ".repeat(200);
    assert!(screen_digest(&long, "").chars().count() <= 240);
    // The masked code's tail, and pieces of a split token too short for the secret patterns.
    let digest = screen_digest(
        "Code: ************a1B2c3 ok\r\nabcdefghij0123456789_\x1b[1Cklmnopqrstuvwxyz-01234 end",
        "",
    );
    assert_eq!(digest, "Code: ******** ok [redacted] [redacted] end");
}

#[test]
fn connect_takes_a_printed_token_only_once_it_has_all_arrived() {
    let token = format!("sk-ant-oat01-{}", "a1_B-".repeat(20));
    let shown = format!("\x1b[1mYour token:\x1b[0m\r\n{token}\x1b[0m\r\nStore it safely.\r\n");
    assert_eq!(
        printed_token(&shown, "sk-ant-oat", false).as_deref(),
        Some(token.as_str())
    );
    // Still arriving: no verdict until something follows it, or the command has ended.
    assert_eq!(printed_token(&token, "sk-ant-oat", false), None);
    assert_eq!(
        printed_token(&token, "sk-ant-oat", true).as_deref(),
        Some(token.as_str())
    );
    // The CLI naming the format is not a token.
    assert_eq!(
        printed_token(
            "It looks like sk-ant-oat01-… or sk-ant-oat01-abc\n",
            "sk-ant-oat",
            true
        ),
        None
    );
    assert_eq!(printed_token("no such thing\n", "sk-ant-oat", true), None);
    // Painted over a row that had text: the renderer steps over each cell that already shows the right character
    // (here the prompt's `a`, `e` and `d` land where the token has the same letters), so the stream has gaps.
    let token = format!("sk-ant-oat01-{}", "paste-code-here_".repeat(6));
    let old = "Paste code here if prompted > ";
    let mut repaint = format!("{old}\r\n\x1b[1A\r");
    let mut skipped = 0;
    for (at, c) in token.chars().enumerate() {
        if old.chars().nth(at) == Some(c) {
            repaint.push_str("\x1b[1C");
            skipped += 1;
        } else {
            repaint.push(c);
        }
    }
    repaint.push_str("\x1b[K\r\n\x1b[2CStore this token securely.\r\n");
    assert!(skipped > 0, "the case needs a stepped-over cell");
    assert_eq!(token_in(&plain(&repaint), "sk-ant-oat", true), None);
    assert_eq!(printed_token(&repaint, "sk-ant-oat", false), None);
    assert_eq!(
        printed_token(&repaint, "sk-ant-oat", true).as_deref(),
        Some(token.as_str())
    );
    // Stepped over after its 90th character: the stream alone reads a token cut short, the screen all of it.
    let late = format!(
        "{}Q\r{}\x1b[1C{}\r\n",
        " ".repeat(95),
        &token[..95],
        &token[96..]
    );
    let late_token = format!("{}Q{}", &token[..95], &token[96..]);
    assert_eq!(
        token_in(&plain(&late), "sk-ant-oat", true).map(|t| t.len()),
        Some(95)
    );
    assert_eq!(
        printed_token(&late, "sk-ant-oat", true).as_deref(),
        Some(late_token.as_str())
    );
    // Text a repaint erased is not on the screen.
    assert_eq!(
        screen("one\r\ntwo two\x1b[1A\r\x1b[2K\x1b[3Cup\x1b[1B\r\x1b[4C\x1b[K"),
        vec!["   up", "two "]
    );
    // Nor is a piece of one.
    assert_eq!(
        printed_token(&format!("{}\n", &token[..80]), "sk-ant-oat", true),
        None
    );
}

#[test]
fn oauth_retry_waits_for_the_blocked_state() {
    let error =
        "\x1b[31mOAuth error:\x1b[0m That code was not accepted.\r\nPress\x1b[1GEnter to re";
    assert!(!oauth_retry(error), "a partial prompt is still arriving");
    assert!(oauth_retry(&format!("{error}try.")));
    assert!(!oauth_retry("Paste code here if prompted >"));
    assert!(!oauth_retry(
        "Your OAuth token:\nvalid-token\nPress Enter to continue"
    ));
    assert!(
        !oauth_retry("Press Enter to retry"),
        "an unrelated retry is not an OAuth failure"
    );
    assert_eq!(
        oauth_failure("OAuth error: That code wasn't accepted. expired, reused or incomplete"),
        "oauth_code_rejected"
    );
    assert_eq!(
        oauth_failure("OAuth error: fetch failed https://private.example/?code=never-log-this"),
        "oauth_network_error"
    );
    assert_eq!(
        oauth_failure("OAuth error: secret response sk-ant-oat01-never-log-this"),
        "oauth_error"
    );
    // A command that ends by itself: the provider held the token back. Words arrive split by cursor moves.
    for refused in [
        "This\x1b[1Cstep creates a long-lived token, which this policy does\x1b[1Cnot\r\npermit \u{2014} use an API key instead.",
        "Couldn\u{2019}t verify your organization\u{2019}s settings (timeout)",
        "Anthropic reported the token revoked; it was not shown.",
        "The token could not be confirmed revoked and was not shown",
    ] {
        assert_eq!(oauth_failure(refused), "provider_refused", "{refused}");
    }
    assert_eq!(oauth_failure("Your account is on hold."), "account_on_hold");
    assert_eq!(oauth_failure("Opening browser to sign in"), "cli_stopped");
    for category in ["provider_refused", "account_on_hold"] {
        for waiting in [false, true] {
            assert!(failure_message(category, waiting)
                .starts_with("This account was not given a token."));
        }
    }
    assert_eq!(
        failure_message("cli_stopped", false),
        "The sign-in command stopped without signing in"
    );
}

/// An Antigravity Connect signs in as a plan turn runs: in a side home of its own, told it runs over SSH, with no
/// display and no other Google sign-in; the code goes to its input, and its file counts only once `agy acp` starts
/// a session with a model there. Each failure says why in a person's words. The computer's own sign-in, and its
/// keyring, are never touched.
#[test]
fn an_antigravity_connect_signs_in_on_the_side_and_counts_only_what_agy_accepts() {
    const CHILD: &str = "TICO_TEST_AGY_CONNECT";
    let Some(root) = std::env::var_os(CHILD).map(std::path::PathBuf::from) else {
        let root = std::env::temp_dir().join(format!(
            "tico-agy-connect-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(root.join("bin")).unwrap();
        std::fs::create_dir_all(root.join("tmp")).unwrap();
        crate::util::write_script(
            &root.join("bin/agy"),
            r#"#!/usr/bin/env python3
import json, os, sys
env = os.environ
root = env["TICO_TEST_AGY_CONNECT"]
if env.get("SSH_CONNECTION") != "127.0.0.1 0 127.0.0.1 0": sys.exit(3)
if any(env.get(k) for k in ("DISPLAY", "WAYLAND_DISPLAY", "GEMINI_API_KEY", "AGY_ADC_AUTH", "AGY_UNIFIED_LOGIN")): sys.exit(4)
if env.get("AGY_CLI_FORCE_FILE_TOKEN_STORAGE") != "1" or env.get("AGY_ACP_FORCE_FILE_STORAGE") != "1": sys.exit(8)
home = env.get("GEMINI_HOME", "")
if ".tico-switch-" not in home: sys.exit(5)
said = lambda name: os.path.exists(os.path.join(root, name))
legacy_token = os.path.join(home, "antigravity-cli", "antigravity-oauth-token")
unified_token = os.path.join(home, "antigravity-cli", "antigravity-oauth-token-unified")
unified_flag = os.path.join(home, "antigravity-cli", "antigravity-oauth-token-unified-session")
if sys.argv[1:] == ["login", "--no-browser"]:
    if said("old_cli"):
        print('Error: unexpected argument "login".', file=sys.stderr, flush=True)
        sys.exit(1)
    if env["HOME"] == root or ".tico-switch-" not in env["HOME"]:
        sys.exit(11)
    open(os.path.join(root, "login.tmpdir"), "a").write(env.get("TMPDIR", "") + "\n")
    import time
    if said("slow"): time.sleep(2.5)
    if said("silent"): time.sleep(30)
    print("Open this URL in a browser to sign in with Google:\n\n  https://accounts.acme.example/o/oauth2/auth?redirect_uri=https%3A%2F%2Fsignin.acme.example%2Foauth-callback&state=s&response_type=code\n", flush=True)
    print("Paste the authorization code (or full callback URL) and press Enter:", flush=True)
    code = sys.stdin.readline().strip()
    if said("plan_select"):
        print("Select a plan for acme:\n1. Standard\n2. Enterprise\nEnter plan number (1-2):", flush=True)
        sys.stdin.readline()
        sys.exit(1)
    if said("exits"): sys.exit(7)
    if code != "4/pasted-code": sys.exit(6)
    target = os.path.join(env["HOME"], ".gemini", "antigravity-cli")
    os.makedirs(target, exist_ok=True)
    open(os.path.join(target, "antigravity-oauth-token-unified"), "w").write('{"token":{"access_token":"ya29.synthetic-new-access-token"},"unified":true,"id_token_email":"ana@acme.example"}')
    open(os.path.join(target, "antigravity-oauth-token-unified-session"), "w").write("")
    sys.exit(0)
if sys.argv[1:] == ["acp", "--login", "--gemini-dir", home, "--app-data-dir", "antigravity-cli"]:
    open(os.path.join(root, "login.tmpdir"), "a").write(env.get("TMPDIR", "") + "\n")
    print("Open this link: https://accounts.acme.example/o/oauth2/auth?redirect_uri=https%3A%2F%2Fsignin.acme.example%2Foauth-callback&state=s&response_type=code", flush=True)
    print("Then paste the authorization code, or the full URL:", flush=True)
    code = sys.stdin.readline().strip()
    if code != "4/pasted-code": sys.exit(6)
    os.makedirs(os.path.dirname(legacy_token), exist_ok=True)
    open(legacy_token, "w").write('{"token":{"access_token":"ya29.synthetic-legacy-token"}}')
    sys.exit(0)
if sys.argv[1:] != ["acp", "--gemini-dir", home, "--app-data-dir", "antigravity-cli"]:
    sys.exit(2)
token = unified_token if os.path.exists(unified_flag) else legacy_token
# A tool of agy's that ignores SIGTERM and holds its output: it goes with agy's group.
import subprocess, time
helper = subprocess.Popen(["sh", "-c", "trap '' TERM; exec sleep 30"])
open(os.path.join(root, "helper.pid"), "w").write(str(helper.pid))
for line in sys.stdin:
    m = json.loads(line)
    i, method = m["id"], m["method"]
    if method == "initialize" and said("slow"): time.sleep(2.5)
    if method == "initialize" and said("hangs"): time.sleep(30)
    if method == "session/new" and (said("refuses") or not os.path.exists(token) or not os.path.getsize(token)):
        reply = {"error": {"code": -32000, "message": "Authentication required"}}
    elif method == "session/new" and said("subscription"):
        reply = {"error": {"code": -32603, "message": "SUBSCRIPTION_REQUIRED: this account has no Antigravity plan"}}
    elif method == "session/new":
        reply = {"result": {"sessionId": "s1", "configOptions": [{"id": "model", "type": "select", "currentValue": "gemini-4-neon", "options": [{"value": "gemini-4-neon"}]}]}}
    else:
        reply = {"result": {}}
    print(json.dumps(dict(reply, jsonrpc="2.0", id=i)), flush=True)
"#,
        );
        let out = Command::new(std::env::current_exe().unwrap())
            .args([
                "--exact",
                "login::tests::an_antigravity_connect_signs_in_on_the_side_and_counts_only_what_agy_accepts",
                "--nocapture",
            ])
            .env(CHILD, &root)
            .env("PATH", format!("{}:/usr/bin:/bin", root.join("bin").display()))
            .env("HOME", &root)
            .env("TMPDIR", root.join("tmp"))
            .env("DISPLAY", ":0")
            .env("GEMINI_API_KEY", "AIza-computer-key")
            .env("AGY_ADC_AUTH", "1") // the computer's Google Cloud credentials, which no plan may use
            .env("AGY_UNIFIED_LOGIN", "0")
            .env_remove("GEMINI_HOME")
            .env_remove("SSH_CONNECTION")
            .env_remove("AGY_ACP_FORCE_FILE_STORAGE")
            .env_remove("AGY_CLI_FORCE_FILE_TOKEN_STORAGE")
            .env_remove(crate::isolation::UID_ENV)
            .env_remove(crate::isolation::GID_ENV)
            .output()
            .unwrap();
        std::fs::remove_dir_all(&root).ok();
        assert!(
            out.status.success(),
            "{}{}",
            String::from_utf8_lossy(&out.stdout),
            String::from_utf8_lossy(&out.stderr)
        );
        return;
    };
    let own = root.join(".gemini");
    std::fs::create_dir_all(own.join("antigravity-cli")).unwrap();
    std::fs::write(
        own.join("antigravity-cli/antigravity-oauth-token"),
        "computer",
    )
    .unwrap();
    std::fs::create_dir_all(root.join("projects")).unwrap();
    let path = root.join("runner.json");
    std::fs::write(&path, json!({"url": "http://127.0.0.1:9", "token": "synthetic", "runner_id": "r1", "projects_dir": root.join("projects")}).to_string()).unwrap();
    let config = Config::load(&path).unwrap();
    // One a Connect cut off by a stop left: it goes when the runner starts. Another runner's are not its to sweep.
    let sides = plan_sides(&config.state_dir());
    std::fs::create_dir_all(sides.join(".tico-switch-old/antigravity-cli")).unwrap();
    let other = root.join("other-state/plan-sides/.tico-switch-live");
    std::fs::create_dir_all(&other).unwrap();
    sweep_plan_sides(&config.state_dir());
    assert!(!sides.exists() && other.exists());
    let client = crate::client::Client::new(&config.url(), &config.token(), 1, 0).unwrap();
    let runner = Arc::new(Runner::new(
        config.clone(),
        client,
        crate::state::State::open(&root.join("state")).unwrap(),
    ));
    for (id, said) in [
        ("g1", ""),
        ("g2", "refuses"),
        ("g3", "subscription"),
        ("g4", "exits"),
        ("g5", "slow"),
        ("g6", "silent"),
        ("g7", "hangs"),
        ("g8", "old_cli"),
        ("g9", "plan_select"),
    ] {
        if !said.is_empty() {
            std::fs::write(root.join(said), "").unwrap();
        }
        let login = Session::new(&json!({"id": id, "runtime": "antigravity", "kind": "connect"}));
        let (s2, r2, c2) = (login.clone(), runner.clone(), config.clone());
        // The sign-in's deadline: a silent agy fails only there, and in T3 Code's words.
        let lifetime = Duration::from_secs(if said == "silent" { 4 } else { 20 });
        let running = std::thread::spawn(move || run_session(s2, r2, c2, lifetime));
        if said == "silent" {
            running.join().unwrap();
            let i = login.inner.lock().unwrap();
            assert_eq!(
                (i.state.as_str(), i.message.as_str()),
                ("failed", AGY_NOT_RESPONDING)
            );
            drop(i);
            std::fs::remove_file(root.join(said)).unwrap();
            continue;
        }
        // A slow start is said while it lasts, and goes once the link is there: it is not a failure.
        if said == "slow" {
            wait_for(|| login.inner.lock().unwrap().message == AGY_NOT_STARTED);
            assert_eq!(login.inner.lock().unwrap().state, "starting");
        }
        wait_for(|| {
            login
                .inner
                .lock()
                .unwrap()
                .url
                .starts_with("https://accounts.acme.example/o/oauth2/auth")
        });
        assert_eq!(login.inner.lock().unwrap().message, "");
        login.submit("4/pasted-code");
        // The session check that follows is slow to start too: said, and still counted.
        if said == "slow" || said == "hangs" {
            wait_for(|| login.inner.lock().unwrap().message == AGY_NOT_STARTED);
        }
        // A person's Cancel while the check waits on agy ends the Connect then, not at its deadline.
        if said == "hangs" {
            login.canceled.store(true, Ordering::SeqCst);
        }
        running.join().unwrap();
        if let Ok(pid) = std::fs::read_to_string(root.join("helper.pid")) {
            let pid: i32 = pid.trim().parse().unwrap();
            let gone = (0..50).any(|_| {
                std::thread::sleep(Duration::from_millis(20));
                (unsafe { libc::kill(pid, 0) }) == -1
            });
            assert!(gone, "{id}: the tool agy left in its group is gone");
            std::fs::remove_file(root.join("helper.pid")).unwrap();
        }
        let i = login.inner.lock().unwrap();
        if said.is_empty() || said == "slow" || said == "old_cli" {
            let expected = if said == "old_cli" {
                "{\"token\":{\"access_token\":\"ya29.synthetic-legacy-token\"}}"
            } else {
                "{\"token\":{\"access_token\":\"ya29.synthetic-new-access-token\"},\"unified\":true,\"id_token_email\":\"ana@acme.example\"}"
            };
            assert_eq!(i.captured.as_deref().map(str::trim), Some(expected));
            if !said.is_empty() {
                std::fs::remove_file(root.join(said)).unwrap();
            }
        } else {
            if said == "hangs" {
                assert_eq!(i.state, "cancelled", "{}", i.message);
                assert!(i.captured.is_none());
                drop(i);
                std::fs::remove_file(root.join(said)).unwrap();
                continue;
            }
            let why = match said {
                "refuses" => AGY_NO_SESSION.to_string(),
                "subscription" => AGY_SUBSCRIPTION.to_string(),
                "plan_select" => AGY_PLAN_SELECTION_CONNECT.to_string(),
                _ => AGY_NOT_FINISHED.to_string(),
            };
            assert!(i.captured.is_none() && i.state == "failed", "{:?}", i.state);
            assert_eq!(i.message, why);
            std::fs::remove_file(root.join(said)).unwrap();
        }
    }
    assert_eq!(
        std::fs::read_to_string(own.join("antigravity-cli/antigravity-oauth-token")).unwrap(),
        "computer"
    );
    let left: Vec<_> = std::fs::read_dir(&own)
        .unwrap()
        .flatten()
        .map(|e| e.file_name())
        .collect();
    assert_eq!(left, vec![std::ffi::OsString::from("antigravity-cli")]);
    assert_eq!(
        std::fs::read_dir(&sides).map_or(0, |d| d.count()),
        0,
        "no side home stays"
    );
    // Each sign-in kept the computer's own temp folder (T3 Code's), and the runner made no folder of its own for it.
    let used = std::fs::read_to_string(root.join("login.tmpdir")).unwrap();
    assert_eq!(used.lines().count(), 9, "one per sign-in above: {used}");
    for tmp in used.lines() {
        assert_eq!(std::path::Path::new(tmp), std::env::temp_dir(), "{used}");
    }
    assert_eq!(
        std::fs::read_dir(crate::hosts::antigravity::scratch_root()).map_or(0, |d| d.count()),
        0
    );
}

/// The computer's own Antigravity sign-in works with the runner started as a background service, with no keychain or
/// keyring to reach (#4470): every agy Tico starts for it is told it runs over SSH with file storage (T3 Code's), so
/// the sign-in, its check and its turns use the file in ~/.gemini. Sign out sends that home ACP's `logout`.
#[test]
fn the_computers_antigravity_sign_in_is_a_file_it_signs_in_and_out_of_without_a_keychain() {
    const CHILD: &str = "TICO_TEST_AGY_COMPUTER";
    let Some(root) = std::env::var_os(CHILD).map(std::path::PathBuf::from) else {
        let root = std::env::temp_dir().join(format!(
            "tico-agy-computer-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(root.join("bin")).unwrap();
        crate::util::write_script(
            &root.join("bin/agy"),
            r#"#!/usr/bin/env python3
import json, os, sys
env = os.environ
args = sys.argv[1:]
gemini = os.path.join(env["HOME"], ".gemini")
app_dir = os.path.join(env.get("GEMINI_HOME") or gemini, "antigravity-cli")
token = os.path.join(app_dir, "antigravity-oauth-token-unified")
flag = os.path.join(app_dir, "antigravity-oauth-token-unified-session")
if args == ["--version"]:
    print("1.5.31"); sys.exit(0)
# Run as a background service: the keychain cannot be reached, so only a sign-in kept in a file works.
if not env.get("SSH_CONNECTION") or env.get("AGY_CLI_FORCE_FILE_TOKEN_STORAGE") != "1" or env.get("AGY_ACP_FORCE_FILE_STORAGE") != "1":
    print("Authentication required: No browser is available here", file=sys.stderr); sys.exit(9)
if args == ["login", "--no-browser"]:
    print("Open this URL in a browser to sign in with Google:\n\n  https://accounts.acme.example/o/oauth2/auth?redirect_uri=https%3A%2F%2Fsignin.acme.example%2Foauth-callback&state=s&response_type=code\n", flush=True)
    print("Paste the authorization code (or full callback URL) and press Enter:", flush=True)
    if sys.stdin.readline().strip() != "4/pasted-code": sys.exit(6)
    os.makedirs(app_dir, exist_ok=True)
    open(token, "w").write('{"token":{"access_token":"ya29.synthetic-computer-token"},"unified":true}')
    open(flag, "w").write("")
    sys.exit(0)
if args == ["models"]:
    if os.path.exists(token) and os.path.exists(flag): print("gemini-4-neon"); sys.exit(0)
    print("Please sign in"); sys.exit(1)
if args == ["acp", "--gemini-dir", gemini, "--app-data-dir", "antigravity-cli"]:
    for line in sys.stdin:
        m = json.loads(line)
        if m["method"] == "initialize":
            reply = {"result": {"protocolVersion": 1, "agentCapabilities": {"auth": {"logout": {}}}}}
        elif m["method"] == "logout":
            for p in (token, flag):
                if os.path.exists(p): os.remove(p)
            reply = {"result": {}}
        else:
            reply = {"error": {"code": -32601, "message": "Method not found"}}
        print(json.dumps(dict(reply, jsonrpc="2.0", id=m["id"])), flush=True)
    sys.exit(0)
sys.exit(2)
"#,
        );
        let out = Command::new(std::env::current_exe().unwrap())
            .args([
                "--exact",
                "login::tests::the_computers_antigravity_sign_in_is_a_file_it_signs_in_and_out_of_without_a_keychain",
                "--nocapture",
            ])
            .env(CHILD, &root)
            .env("PATH", format!("{}:/usr/bin:/bin", root.join("bin").display()))
            .env("HOME", &root)
            .env_remove("GEMINI_HOME")
            .env_remove("GEMINI_API_KEY")
            .env_remove("SSH_CONNECTION")
            .env_remove("AGY_ACP_FORCE_FILE_STORAGE")
            .env_remove("AGY_CLI_FORCE_FILE_TOKEN_STORAGE")
            .env_remove(crate::isolation::UID_ENV)
            .env_remove(crate::isolation::GID_ENV)
            .output()
            .unwrap();
        std::fs::remove_dir_all(&root).ok();
        assert!(
            out.status.success(),
            "{}{}",
            String::from_utf8_lossy(&out.stdout),
            String::from_utf8_lossy(&out.stderr)
        );
        return;
    };
    std::fs::create_dir_all(root.join("projects")).unwrap();
    let path = root.join("runner.json");
    std::fs::write(&path, json!({"url": "http://127.0.0.1:9", "token": "synthetic", "runner_id": "r1", "projects_dir": root.join("projects")}).to_string()).unwrap();
    let config = Config::load(&path).unwrap();
    let client = crate::client::Client::new(&config.url(), &config.token(), 1, 0).unwrap();
    let runner = Arc::new(Runner::new(
        config.clone(),
        client,
        crate::state::State::open(&root.join("state")).unwrap(),
    ));
    let token = root.join(".gemini/antigravity-cli/antigravity-oauth-token-unified");
    let login = Session::new(&json!({"id": "c1", "runtime": "antigravity", "kind": "sign_in"}));
    let (s2, r2, c2) = (login.clone(), runner.clone(), config.clone());
    let running = std::thread::spawn(move || run_session(s2, r2, c2, Duration::from_secs(20)));
    wait_for(|| {
        login
            .inner
            .lock()
            .unwrap()
            .url
            .starts_with("https://accounts.acme.example/o/oauth2/auth")
    });
    login.submit("4/pasted-code");
    running.join().unwrap();
    {
        let i = login.inner.lock().unwrap();
        assert_eq!(i.state, "signed_in", "{}", i.message);
    }
    assert!(std::fs::read_to_string(&token)
        .unwrap()
        .contains("ya29.synthetic-computer-token"));
    let out = Session::new(&json!({"id": "c2", "runtime": "antigravity", "kind": "sign_out"}));
    run_sign_out(out.clone(), runner.clone(), config.clone());
    let i = out.inner.lock().unwrap();
    assert_eq!(
        (i.state.as_str(), i.message.as_str()),
        ("signed_out", AGY_SIGNED_OUT)
    );
    assert!(!token.exists());
    drop(i);
    // Antigravity has no subscription profiles: removing one is refused before any agy starts, so no home is ever
    // signed out with a logout it was never sent.
    std::fs::create_dir_all(token.parent().unwrap()).unwrap();
    std::fs::write(&token, "computer").unwrap();
    let gone = Session::new(
        &json!({"id": "c3", "runtime": "antigravity", "kind": "remove", "profile": "acme"}),
    );
    run_remove(gone.clone(), runner.clone(), config.clone());
    let i = gone.inner.lock().unwrap();
    assert_eq!(
        (i.state.as_str(), i.message.as_str()),
        (
            "failed",
            "Removing a subscription from the app is not available for antigravity"
        )
    );
    assert_eq!(std::fs::read_to_string(&token).unwrap(), "computer");
}

#[test]
fn agy_failure_and_login_fallback_match_orca_and_t3code_cases() {
    assert!(is_unsupported_agy_login_command(
        r#"Error: unknown command "login" for "agy""#
    ));
    assert!(is_unsupported_agy_login_command(
        r#"Error: unexpected argument "login"."#
    ));
    assert!(is_unsupported_agy_login_command(
        "Error: unknown flag: --no-browser"
    ));
    assert!(is_unsupported_agy_login_command(
        "flag provided but not defined: -no-browser"
    ));
    assert!(!is_unsupported_agy_login_command(
        r#"Error: unexpected argument "other"."#
    ));
    assert!(!is_unsupported_agy_login_command(
        "Error: unknown flag: --no-browser-extra"
    ));

    assert_eq!(
        agy_failure(
            "Error: unified Google session is active; run 'agy login' to sign in again",
            None,
            Some(1),
            false,
        ),
        AGY_UNIFIED_ACTIVE
    );
    assert_eq!(
        agy_failure(
            "Error: unified Google session is active; run 'agy login' to sign in again",
            None,
            Some(1),
            true,
        ),
        AGY_UNIFIED_ACTIVE_CONNECT
    );
    // Multi-plan Enterprise EOF prints both Select a plan and cancelled; plan selection must win.
    assert_eq!(
        agy_failure(
            "Select a plan for acme:\n1. Standard\nEnter plan number (1-1):\nError: login cancelled",
            None,
            Some(1),
            false,
        ),
        AGY_PLAN_SELECTION
    );
    assert_eq!(
        agy_failure("billing plan selection is required", None, Some(1), true),
        AGY_PLAN_SELECTION_CONNECT
    );
    assert_eq!(
        agy_failure(
            "Error: onboarding failed: account is ineligible",
            None,
            Some(1),
            true,
        ),
        AGY_INELIGIBLE
    );
    assert_eq!(
        agy_failure(
            r#"couldn't log in: Post "https://oauth2.googleapis.com/token": dial tcp: lookup oauth2.googleapis.com: no such host"#,
            None,
            Some(1),
            true,
        ),
        AGY_UNREACHABLE
    );
    assert_eq!(
        agy_failure(
            r#"couldn't log in: token exchange failed: oauth2: "invalid_grant" "Malformed auth code.""#,
            None,
            Some(1),
            true,
        ),
        AGY_BAD_CODE
    );
    // A post-login session check failing with invalid_grant must report AGY_NO_SESSION, not a bad pasted code.
    assert_eq!(
        agy_failure(
            "",
            Some(r#"authenticate: oauth2: "invalid_grant""#),
            Some(0),
            true,
        ),
        AGY_NO_SESSION
    );
    assert_eq!(
        agy_failure("Error: access_denied", None, Some(1), true),
        AGY_NOT_APPROVED
    );
}

/// A Connect relays the link, leaves the login it does not need alone, and holds its one result for the server.
#[test]
fn connect_captures_the_result_and_leaves_the_computers_own_login() {
    const CHILD: &str = "TICO_TEST_CONNECT";
    let token = format!("sk-ant-oat01-{}", "x".repeat(95));
    let Some(root) = std::env::var_os(CHILD).map(std::path::PathBuf::from) else {
        let root =
            std::env::temp_dir().join(format!("tico-connect-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(root.join("bin")).unwrap();
        crate::util::write_script(
            &root.join("bin/claude"),
            &format!(
                r#"#!/bin/sh
case "$*" in
  setup-token)
    test -z "$ANTHROPIC_API_KEY" || exit 3
    echo 'Use the url below to sign in'; echo 'https://claude.example/authorize?x=1'; echo 'Paste code here if prompted >'
    # Like the real CLI: an Enter that arrives with the code is part of a paste, and the sign-in never finishes.
    stty -icanon min 1 time 0
    code=$(head -c 11)
    stty min 0 time 5
    test -z "$(head -c 1)" || exit 6
    stty icanon min 1
    read rest
    test "$code" = pasted-code || exit 4
    if test -e "$HOME/rejects-code"; then
      trap 'touch "$HOME/rejected-stopped"; exit 0' TERM
      printf "\033[31mOAuth error:\033[0m That code wasn't accepted. %s {token}\r\nPress\033[1GEnter to retry." "$code"
      while :; do sleep 0.1; done
    fi
    if test -e "$HOME/refuses"; then
      # Like the real CLI when the account's organization holds the token back: no retry, it ends by itself.
      # Its last screen has the masked code with its tail, a link, and a token a repaint split into three pieces.
      printf "\033[2C%s ************d-code https://claude.example/authorize?x=1\r\n" "$code"
      printf "sk-ant-oat01-abcdefghijklmnopqrstuvwxyz0123\033[1CQq7Qq7Qq7Qq7Qq7Qq7Qq7\033[1CZz9Zz9Zz9Zz9Zz9Zz9Zz9\r\n"
      printf "\033[2CThis\033[1Cstep creates a long-lived token, which this policy does\033[1Cnot permit.\r\n"
      exit 0
    fi
    echo 'Your OAuth token:'; echo '{token}'; echo 'Store it safely.'
    test ! -e "$HOME/fails-after-token" || exit 7
    sleep 30 ;;
  --version) echo 1.0.0 ;;
  *) exit 2 ;;
esac
"#
            ),
        );
        crate::util::write_script(
            &root.join("bin/codex"),
            r#"#!/bin/sh
case "$*" in
  "login --device-auth")
    echo 'Open https://auth.example/device'; echo 'Enter code ABCD-1234'
    case "$CODEX_HOME" in *.tico-switch-*) ;; *) exit 5 ;; esac
    echo '{"tokens":{"refresh_token":"r-new"}}' > "$CODEX_HOME/auth.json"
    test ! -e "$HOME/fails-after-token" || exit 7 ;;
  --version) echo 1.0.0 ;;
  *) exit 2 ;;
esac
"#,
        );
        let mut cmd = Command::new(std::env::current_exe().unwrap());
        cmd.args([
            "--exact",
            "login::tests::connect_captures_the_result_and_leaves_the_computers_own_login",
            "--nocapture",
        ])
        .env(CHILD, &root)
        .env(
            "PATH",
            format!("{}:/usr/bin:/bin", root.join("bin").display()),
        )
        .env("HOME", &root)
        .env("CODEX_HOME", root.join(".codex"))
        .env("ANTHROPIC_API_KEY", "own-key")
        .env_remove(crate::isolation::UID_ENV)
        .env_remove(crate::isolation::GID_ENV);
        let out = cmd.output().unwrap();
        std::fs::remove_dir_all(&root).ok();
        assert!(
            out.status.success(),
            "{}{}",
            String::from_utf8_lossy(&out.stdout),
            String::from_utf8_lossy(&out.stderr)
        );
        let diagnostics = String::from_utf8_lossy(&out.stdout);
        for phase in [
            "cli_started",
            "instructions_ready",
            "code_received",
            "code_written",
            "enter_written",
            "oauth_code_rejected",
            "final_screen",
            "provider_refused",
            "credential_captured",
            "cli_exited",
            "canceled",
        ] {
            assert!(
                diagnostics.contains(&format!("\"phase\":\"{phase}\"")),
                "missing {phase}: {diagnostics}"
            );
        }
        assert!(
            !diagnostics.contains("pasted-code")
                && !diagnostics.contains("sk-ant-oat")
                && !diagnostics.contains("abcdefghijklmnop")
                && !diagnostics.contains("Qq7Qq7")
                && !diagnostics.contains("Zz9Zz9")
                && !diagnostics.contains("d-code")
                && !diagnostics.contains("https://claude.example"),
            "secret in diagnostics: {diagnostics}"
        );
        let last = diagnostics
            .lines()
            .find(|l| {
                l.contains("\"phase\":\"final_screen\"") && l.contains("\"login_id\":\"refused\"")
            })
            .expect("the refused sign-in's last screen is logged");
        assert!(
            last.contains("\"reason\":\"provider_refused\"")
                && last.contains("this policy does not permit"),
            "{last}"
        );
        return;
    };
    std::fs::create_dir_all(root.join("projects")).unwrap();
    std::fs::create_dir_all(root.join(".codex")).unwrap();
    std::fs::write(root.join(".codex/auth.json"), "{\"own\":true}").unwrap();
    let path = root.join("runner.json");
    std::fs::write(&path, json!({"url": "http://127.0.0.1:9", "token": "synthetic", "runner_id": "r1", "projects_dir": root.join("projects")}).to_string()).unwrap();
    let config = Config::load(&path).unwrap();
    let client = crate::client::Client::new(&config.url(), &config.token(), 1, 0).unwrap();
    let runner = Arc::new(Runner::new(
        config.clone(),
        client,
        crate::state::State::open(&root.join("state")).unwrap(),
    ));

    // Claude Code prints it; the pasted code reaches the CLI, and the token is never in what is reported.
    let login = Session::new(&json!({"id": "c1", "runtime": "claude", "kind": "connect"}));
    let (s2, r2, c2) = (login.clone(), runner.clone(), config.clone());
    let running = std::thread::spawn(move || run_session(s2, r2, c2, Duration::from_secs(20)));
    wait_for(|| {
        login
            .inner
            .lock()
            .unwrap()
            .url
            .starts_with("https://claude.example/")
    });
    login.submit("pasted-code");
    running.join().unwrap();
    {
        let i = login.inner.lock().unwrap();
        assert_eq!(i.captured.as_deref(), Some(token.as_str()));
        assert!(!i.finished, "it ends once the server has taken the value");
        assert!(i.lines.is_empty() && i.raw.is_empty());
    }
    let shown = login.report().map(|b| b.to_string()).unwrap_or_default();
    assert!(!shown.contains("sk-ant"), "{shown}");

    // Codex leaves a file in a home of its own, and the computer's own login stays.
    let login = Session::new(&json!({"id": "c2", "runtime": "codex", "kind": "connect"}));
    run_session(
        login.clone(),
        runner.clone(),
        config.clone(),
        Duration::from_secs(20),
    );
    assert_eq!(
        login
            .inner
            .lock()
            .unwrap()
            .captured
            .as_deref()
            .map(str::trim),
        Some("{\"tokens\":{\"refresh_token\":\"r-new\"}}")
    );
    assert_eq!(
        std::fs::read_to_string(root.join(".codex/auth.json")).unwrap(),
        "{\"own\":true}"
    );
    let left: Vec<_> = std::fs::read_dir(root.join(".codex"))
        .unwrap()
        .flatten()
        .map(|e| e.file_name())
        .collect();
    assert_eq!(left.len(), 1, "no side home stays: {left:?}");

    // A command that says it failed gives nothing, whatever it printed or wrote first.
    std::fs::write(root.join("fails-after-token"), "").unwrap();
    for (id, runtime) in [("c4", "claude"), ("c5", "codex")] {
        let login = Session::new(&json!({"id": id, "runtime": runtime, "kind": "connect"}));
        let (s2, r2, c2) = (login.clone(), runner.clone(), config.clone());
        let running = std::thread::spawn(move || run_session(s2, r2, c2, Duration::from_secs(20)));
        if runtime == "claude" {
            wait_for(|| !login.inner.lock().unwrap().url.is_empty());
            login.submit("pasted-code");
        }
        running.join().unwrap();
        let i = login.inner.lock().unwrap();
        assert!(
            i.captured.is_none() && i.finished && i.state == "failed",
            "{runtime}: {}",
            i.state
        );
    }
    std::fs::remove_file(root.join("fails-after-token")).unwrap();

    // A rejected code leaves the real CLI alive waiting for Enter. End it so the browser can offer a fresh
    // attempt, without exposing even an error that echoes the code or includes a token.
    std::fs::write(root.join("rejects-code"), "").unwrap();
    let login = Session::new(&json!({"id": "rejected", "runtime": "claude", "kind": "connect"}));
    let (s2, r2, c2) = (login.clone(), runner.clone(), config.clone());
    let running = std::thread::spawn(move || run_session(s2, r2, c2, Duration::from_secs(20)));
    wait_for(|| !login.inner.lock().unwrap().url.is_empty());
    login.submit("pasted-code");
    wait_for(|| login.inner.lock().unwrap().finished);
    running.join().unwrap();
    assert_eq!(state(&login).0, "failed");
    assert!(
        root.join("rejected-stopped").exists(),
        "the blocked command was stopped"
    );
    {
        let i = login.inner.lock().unwrap();
        assert!(i.captured.is_none() && i.raw.is_empty() && i.lines.is_empty());
    }
    let shown = login.report().unwrap().to_string();
    assert!(
        !shown.contains("pasted-code") && !shown.contains("sk-ant"),
        "{shown}"
    );
    assert!(!login.inner.lock().unwrap().message.is_empty());
    std::fs::remove_file(root.join("rejects-code")).unwrap();

    // The code is taken, then the command ends by itself with no token and no error to retry: the person reads why,
    // in Tico's words, and the runner's log keeps the scrubbed last screen.
    std::fs::write(root.join("refuses"), "").unwrap();
    let login = Session::new(&json!({"id": "refused", "runtime": "claude", "kind": "connect"}));
    let (s2, r2, c2) = (login.clone(), runner.clone(), config.clone());
    let running = std::thread::spawn(move || run_session(s2, r2, c2, Duration::from_secs(20)));
    wait_for(|| !login.inner.lock().unwrap().url.is_empty());
    login.submit("pasted-code");
    running.join().unwrap();
    assert_eq!(
        state(&login),
        (
            "failed".to_string(),
            "This account was not given a token. Its organization's settings may not allow it."
                .to_string()
        )
    );
    {
        let i = login.inner.lock().unwrap();
        assert!(i.captured.is_none() && i.finished && i.raw.is_empty() && i.lines.is_empty());
    }
    let recent = crate::util::recent_errors();
    assert!(
        recent
            .iter()
            .any(|l| l.contains("final_screen") && l.contains("provider_refused"))
            && recent.iter().any(|l| l.contains("failed_steps")
                && l.contains("\"login_id\":\"refused\"")
                && l.contains("cli_started@")
                && l.contains(" enter_written@")
                && l.contains("=0 provider_refused@")),
        "the heartbeat carries the category: {recent:?}"
    );
    // What the server is told: the phases in order, the category and the scrubbed screen, with no link, typed
    // code or token-shaped text, and the CLI's words nowhere a person reads them.
    let body = login.report().unwrap();
    let shown = body.to_string();
    assert!(
        !shown.contains("pasted-code")
            && !shown.contains("sk-ant")
            && !shown.contains("abcdefghijklmnop")
            && !shown.contains("Qq7Qq7")
            && !shown.contains("Zz9Zz9")
            && !shown.contains("d-code")
            && !shown.contains("https://"),
        "{shown}"
    );
    assert!(!body["message"].as_str().unwrap().contains("policy"));
    let trace = &body["trace"];
    assert_eq!(trace["category"], "provider_refused");
    assert!(
        trace["screen"]
            .as_str()
            .unwrap()
            .contains("this policy does not permit"),
        "{trace}"
    );
    let phases: Vec<&str> = trace["phases"]
        .as_array()
        .unwrap()
        .iter()
        .map(|p| p["phase"].as_str().unwrap())
        .collect();
    assert_eq!(
        phases,
        [
            "cli_started",
            "instructions_ready",
            "code_received",
            "code_written",
            "enter_written",
            "cli_exited",
            "provider_refused",
            "failed"
        ]
    );
    assert_eq!(trace["phases"][5]["exit_code"], 0);
    // A server from before `trace` refused it: the verdict is said again without.
    login.diag.lock().unwrap().refused = true;
    login.inner.lock().unwrap().dirty = true;
    assert!(login.report().unwrap().get("trace").is_none());
    std::fs::remove_file(root.join("refuses")).unwrap();

    // Cancelled: nothing is captured.
    let login = Session::new(&json!({"id": "c3", "runtime": "claude", "kind": "connect"}));
    let (s2, r2, c2) = (login.clone(), runner.clone(), config.clone());
    let running = std::thread::spawn(move || run_session(s2, r2, c2, Duration::from_secs(20)));
    wait_for(|| !login.inner.lock().unwrap().url.is_empty());
    login.canceled.store(true, Ordering::SeqCst);
    running.join().unwrap();
    let i = login.inner.lock().unwrap();
    assert!(i.captured.is_none() && i.finished && i.state == "cancelled");
}

#[test]
fn a_switch_whose_setup_fails_leaves_no_side_folder() {
    use std::os::unix::fs::PermissionsExt;
    if unsafe { libc::geteuid() } == 0 {
        return; // root reads an unreadable file, so the copy below would not fail
    }
    let home = std::env::temp_dir().join(format!("tico-switch-setup-{}", std::process::id()));
    std::fs::create_dir_all(&home).unwrap();
    // Claude Code seeds the side home with .claude.json; one the copy cannot read fails the setup.
    let seed = home.join(".claude.json");
    std::fs::write(&seed, "{}").unwrap();
    std::fs::set_permissions(&seed, std::fs::Permissions::from_mode(0o000)).unwrap();
    let env: Env = [
        ("HOME".to_string(), home.display().to_string()),
        ("PATH".to_string(), std::env::var("PATH").unwrap()),
    ]
    .into();
    let err = begin_switch("claude", "setup1", &env, None, &home.join("state")).unwrap_err();
    assert!(err.starts_with("cp failed"), "{err}");
    assert!(
        !home.join(".tico-switch-setup1").exists(),
        "the half-made side home is gone"
    );
    let notes = std::fs::read_dir(SideNote::folder(&home.join("state")));
    assert_eq!(notes.unwrap().count(), 0);
    std::fs::set_permissions(&seed, std::fs::Permissions::from_mode(0o600)).unwrap();
    std::fs::remove_dir_all(&home).unwrap();
}

/// A runner stopped at any point of a switch puts the old login back when it starts again.
#[test]
fn a_switch_cut_off_by_a_stop_is_undone_at_the_next_start() {
    let root = std::env::temp_dir().join(format!("tico-switch-cut-{}", uuid::Uuid::new_v4()));
    let (home, state) = (root.join("home"), root.join("state"));
    let env: Env = [
        ("HOME".to_string(), home.display().to_string()),
        ("PATH".to_string(), std::env::var("PATH").unwrap()),
    ]
    .into();
    let read = |rel: &str| std::fs::read_to_string(home.join(rel)).ok();
    let (creds, settings) = (".claude/.credentials.json", ".claude.json");
    let files = vec![creds.to_string(), settings.to_string()];
    // Another runner of the same user is part way through one of its own: it stays.
    let other = home.join(".tico-switch-other");
    std::fs::create_dir_all(&other).unwrap();
    for cut in [
        "signing in",
        "old half kept",
        "old kept",
        "old out",
        "all in",
        "over",
    ] {
        std::fs::create_dir_all(home.join(".claude")).unwrap();
        std::fs::write(home.join(creds), "old").unwrap();
        let _ = std::fs::remove_file(home.join(settings)); // the old login had none
        let mut note = begin_switch("claude", "cut1", &env, None, &state).unwrap();
        std::fs::create_dir_all(note.side.join(".claude")).unwrap();
        for rel in &files {
            std::fs::write(note.side.join(rel), "new").unwrap();
        }
        if cut != "signing in" {
            note.start_moving(&files, &state, &env).unwrap();
        }
        match cut {
            "signing in" => {}
            "old half kept" | "old kept" => {
                std::fs::create_dir_all(note.side.join(OLD).join(".claude")).unwrap();
                let kept = note.side.join(OLD).join(creds);
                if cut == "old kept" {
                    std::fs::write(kept, "old").unwrap();
                } else {
                    std::fs::write(format!("{}.part", kept.display()), "o").unwrap();
                }
            }
            // As a runner that moved the old login out first leaves it.
            "old out" => {
                std::fs::create_dir_all(note.side.join(OLD).join(".claude")).unwrap();
                std::fs::rename(home.join(creds), note.side.join(OLD).join(creds)).unwrap();
            }
            _ => {
                assert!(adopt_files(&files, &home, &note.side, &env).is_ok());
                assert_eq!(read(creds).as_deref(), Some("new"));
            }
        }
        if cut == "over" {
            (note.moving, note.added) = (vec![], vec![]);
            note.save(&state).unwrap();
        }
        end_switches(&state);
        let want = if cut == "over" { "new" } else { "old" };
        assert_eq!(read(creds).as_deref(), Some(want), "{cut}");
        assert_eq!(read(settings).is_some(), cut == "over", "{cut}");
        assert!(!note.side.exists() && other.exists(), "{cut}");
        let notes = std::fs::read_dir(SideNote::folder(&state)).unwrap();
        assert_eq!(notes.count(), 0, "{cut}");
    }
    std::fs::remove_dir_all(&root).unwrap();
}

/// A person who signs in while the runner is down keeps that login, however far the switch had got.
#[test]
fn a_sign_in_made_after_a_switch_was_cut_off_stays() {
    let root = std::env::temp_dir().join(format!("tico-switch-own-{}", uuid::Uuid::new_v4()));
    let (home, state) = (root.join("home"), root.join("state"));
    let env: Env = [
        ("HOME".to_string(), home.display().to_string()),
        ("PATH".to_string(), std::env::var("PATH").unwrap()),
    ]
    .into();
    let (creds, settings) = (".claude/.credentials.json", ".claude.json");
    let files = vec![creds.to_string(), settings.to_string()];
    for moved in 0..=files.len() {
        std::fs::create_dir_all(home.join(".claude")).unwrap();
        for rel in &files {
            std::fs::write(home.join(rel), "old").unwrap();
        }
        let mut note = begin_switch("claude", "own1", &env, None, &state).unwrap();
        std::fs::create_dir_all(note.side.join(".claude")).unwrap();
        for rel in &files {
            std::fs::write(note.side.join(rel), "new").unwrap();
        }
        note.start_moving(&files, &state, &env).unwrap();
        assert!(adopt_files(&files[..moved], &home, &note.side, &env).is_ok());
        for rel in &files {
            std::fs::write(home.join(rel), "own").unwrap();
        }
        end_switches(&state);
        for rel in &files {
            let now = std::fs::read_to_string(home.join(rel)).unwrap();
            assert_eq!(now, "own", "{rel}, {moved} moved");
        }
        assert!(!note.side.exists(), "{moved} moved");
        let notes = std::fs::read_dir(SideNote::folder(&state)).unwrap();
        assert_eq!(notes.count(), 0, "{moved} moved");
    }
    std::fs::remove_dir_all(&root).unwrap();
}

/// A turn may start at any moment of a switch, and a Codex that finds no `auth.json` ends it as signed out.
#[test]
fn a_switch_never_leaves_the_home_without_a_login() {
    let root = std::env::temp_dir().join(format!("tico-switch-gap-{}", uuid::Uuid::new_v4()));
    let (home, bin, seen) = (root.join("home"), root.join("bin"), root.join("seen"));
    let side = home.join("side");
    for dir in [&side, &bin] {
        std::fs::create_dir_all(dir).unwrap();
    }
    let auth = home.join("auth.json");
    std::fs::write(&auth, "old").unwrap();
    std::fs::write(side.join("auth.json"), "new").unwrap();
    // Every file command of the switch notes the login it finds before it does its work.
    for name in ["mkdir", "cp", "mv", "rm"] {
        let (auth, seen) = (auth.display(), seen.display());
        let script = format!(
            "#!/bin/sh\n{{ cat '{auth}' || printf none; echo; }} >> '{seen}'\nexec /bin/{name} \"$@\"\n"
        );
        crate::util::write_script(&bin.join(name), &script);
    }
    let env: Env = [
        ("HOME".to_string(), home.display().to_string()),
        (
            "PATH".to_string(),
            format!("{}:/usr/bin:/bin", bin.display()),
        ),
    ]
    .into();
    let read = |path| std::fs::read_to_string(path).unwrap();
    let Ok(moved) = adopt_files(&["auth.json".to_string()], &home, &side, &env) else {
        panic!("the new login could not be put in place");
    };
    assert_eq!(read(&auth), "new");
    restore(&moved, &env).unwrap();
    assert_eq!(read(&auth), "old");
    let seen = read(&seen);
    let (last, before) = seen
        .lines()
        .collect::<Vec<_>>()
        .split_last()
        .map(|(l, b)| (*l, b.to_vec()))
        .unwrap();
    assert!(
        before.len() > 2 && before.iter().all(|s| *s == "old"),
        "{seen}"
    );
    assert_eq!(last, "new");
    std::fs::remove_dir_all(&root).unwrap();
}

#[test]
fn login_and_verdict_commands_use_the_bot_identity_and_profile_home() {
    const CHILD: &str = "TICO_TEST_LOGIN_IDENTITY";
    if std::env::var_os(CHILD).is_none() {
        // A separate process keeps the configured isolation identity out of other parallel tests.
        let uid = if unsafe { libc::geteuid() } == 10003 {
            10004
        } else {
            10003
        };
        let out = Command::new(std::env::current_exe().unwrap())
            .args([
                "--exact",
                "login::tests::login_and_verdict_commands_use_the_bot_identity_and_profile_home",
                "--nocapture",
            ])
            .env(CHILD, "1")
            .env(crate::isolation::UID_ENV, uid.to_string())
            .env(crate::isolation::GID_ENV, "10002")
            .output()
            .unwrap();
        assert!(
            out.status.success(),
            "{}{}",
            String::from_utf8_lossy(&out.stdout),
            String::from_utf8_lossy(&out.stderr)
        );
        return;
    }
    let uid = std::env::var(crate::isolation::UID_ENV).unwrap();
    let env: Env = [("HOME".into(), "/subscriptions/acme/claude".into())]
        .into_iter()
        .collect();
    for args in [
        &["auth", "login", "--claudeai"][..],
        &["auth", "status", "--json"][..],
    ] {
        let command = model_command("claude", args, &env);
        let mut expected = vec![
            crate::isolation::SETPRIV.into(),
            format!("--reuid={uid}"),
            "--regid=10002".into(),
            "--clear-groups".into(),
            "--inh-caps=-all".into(),
            "--ambient-caps=-all".into(),
            "--no-new-privs".into(),
            "claude".into(),
        ];
        expected.extend(args.iter().map(|s| s.to_string()));
        assert_eq!(crate::isolation::switched(&command), expected);
        assert!(command.get_envs().any(|(key, value)| key == "HOME"
            && value == Some(std::ffi::OsStr::new("/subscriptions/acme/claude"))));
    }
}

#[test]
fn a_profiles_claude_sign_in_drops_an_inherited_claude_config_dir() {
    const CHILD: &str = "TICO_TEST_LOGIN_CONFIG_DIR";
    let Some(root) = std::env::var_os(CHILD).map(std::path::PathBuf::from) else {
        // A process of its own: the runner's environment points Claude at a folder outside every profile.
        let root = std::env::temp_dir().join(format!(
            "tico-login-config-dir-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(root.join("bin")).unwrap();
        crate::util::write_script(
            &root.join("bin/claude"),
            crate::profiles::tests::FAKE_CLAUDE_LOGIN,
        );
        let out = Command::new(std::env::current_exe().unwrap())
            .args([
                "--exact",
                "login::tests::a_profiles_claude_sign_in_drops_an_inherited_claude_config_dir",
                "--nocapture",
            ])
            .env(CHILD, &root)
            .env(
                "PATH",
                format!("{}:/usr/bin:/bin", root.join("bin").display()),
            )
            .env("HOME", &root)
            .env("CLAUDE_CONFIG_DIR", root.join("outside"))
            .env_remove(crate::isolation::UID_ENV)
            .env_remove(crate::isolation::GID_ENV)
            .output()
            .unwrap();
        std::fs::remove_dir_all(&root).ok();
        let said = String::from_utf8_lossy(&out.stdout);
        assert!(
            out.status.success() && said.contains("1 passed"),
            "{said}{}",
            String::from_utf8_lossy(&out.stderr)
        );
        return;
    };
    let outside = root.join("outside");
    std::fs::create_dir_all(&outside).unwrap();
    std::fs::create_dir_all(root.join("projects")).unwrap();
    std::fs::write(outside.join("sentinel"), "x").unwrap();
    let path = root.join("runner.json");
    std::fs::write(&path, json!({"url": "http://127.0.0.1:9", "token": "t", "runner_id": "r1", "projects_dir": root.join("projects"),
                                  "profiles": {"acme": {"dir": root.join("acme")}}, "default_profile": "acme"}).to_string()).unwrap();
    let config = Config::load(&path).unwrap();
    // Named (Settings > Computers on a profile) and the default profile alike.
    for name in ["acme", ""] {
        let (exe, env, profile) = login_env("claude", &config, name).unwrap();
        assert_eq!(profile.unwrap().name, "acme");
        assert_eq!(env["HOME"], root.join("acme/claude").display().to_string());
        assert!(!env.contains_key("CLAUDE_CONFIG_DIR"), "{env:?}");
        // The sign-in runs with exactly this environment (spawn: model_command), so it writes in the profile only.
        assert!(model_command(&exe, &["auth", "login", "--claudeai"], &env)
            .status()
            .unwrap()
            .success());
        assert!(root.join("acme/claude/.claude/.credentials.json").is_file());
        std::fs::remove_dir_all(root.join("acme")).unwrap();
    }
    let left: Vec<_> = std::fs::read_dir(&outside)
        .unwrap()
        .flatten()
        .map(|e| e.file_name())
        .collect();
    assert_eq!(left, vec![std::ffi::OsString::from("sentinel")]);
}

/// A stand-in `codex`, each run recorded in $HOME/runs: `login status` reads $CODEX_HOME/auth.json (on a switch's
/// side home it first waits for $HOME/release while $HOME/hold-probe is there; in the real home it says signed
/// out while $HOME/refuse is there), `logout` removes it (unless $HOME/stuck), `login --device-auth` shows a
/// code and writes a new login (or hangs while $HOME/slow is there), and `login --with-api-key` writes a key login,
/// which `login status` words as Codex before 0.180 did, or as $HOME/key-words has it.
const FAKE_CODEX: &str = r#"#!/bin/sh
home="${CODEX_HOME:-$HOME/.codex}"
echo "$@" >> "$HOME/runs"
case "$1 $2" in
  "login status")
    case "$home" in
      *tico-switch-*) if [ -f "$HOME/hold-probe" ]; then : > "$HOME/probing"; n=0; while [ ! -f "$HOME/release" ] && [ $n -lt 200 ]; do sleep 0.05; n=$((n+1)); done; fi ;;
      *) if [ -f "$HOME/refuse" ]; then echo "Not logged in"; exit 1; fi ;;
    esac
    if grep -q '^apikey' "$home/auth.json" 2>/dev/null; then cat "$HOME/key-words" 2>/dev/null || echo "Logged in using an API key - sk-***"; exit 0; fi
    if [ -f "$home/auth.json" ]; then echo "Logged in using ChatGPT"; exit 0; fi; echo "Not logged in"; exit 1 ;;
  "logout ") [ -f "$HOME/stuck" ] || rm -f "$home/auth.json"; exit 0 ;;
  "login --with-api-key")
    read key
    mkdir -p "$home"; echo "apikey $key" > "$home/auth.json"; exit 0 ;;
  "login --device-auth")
    echo "Open https://auth.openai.com/codex/device"; echo "Enter this one-time code"; echo "ABCD-1234"
    if [ -f "$HOME/slow" ]; then sleep 30; exit 1; fi
    mkdir -p "$home"; echo new > "$home/auth.json"; exit 0 ;;
esac
exit 2
"#;

/// How `codex login status` words a key login: before 0.180, and since.
const OLD_KEY_WORDS: &str = "Logged in using an API key - sk-***\n";
const NEW_KEY_WORDS: &str =
    "API key configured - sk-made-***bcdef\nAuthentication is checked when you send a request.\n";

fn session(kind: &str) -> Arc<Session> {
    Session::new(
        &json!({"id": format!("l{}", uuid::Uuid::new_v4().simple()), "runtime": "codex", "kind": kind}),
    )
}

fn state(s: &Session) -> (String, String) {
    let i = s.inner.lock().unwrap();
    (i.state.clone(), i.message.clone())
}

fn wait_for(what: impl Fn() -> bool) {
    let until = Instant::now() + Duration::from_secs(10);
    while !what() && Instant::now() < until {
        std::thread::sleep(Duration::from_millis(20));
    }
    assert!(what(), "timed out waiting");
}

/// Run a switch on its own thread, the way the relay does, with `server` standing in for Tico's answer once the
/// runner says it is finishing (true: confirmed; false: it had been canceled).
fn switch_with(
    runner: &Arc<Runner>,
    config: &Config,
    server: Option<bool>,
) -> (Arc<Session>, std::thread::JoinHandle<()>) {
    let s = session("switch");
    let (s2, r2, c2) = (s.clone(), runner.clone(), config.clone());
    let running = std::thread::spawn(move || run_session(s2, r2, c2, Duration::from_secs(20)));
    if let Some(confirm) = server {
        answer_finishing(&s, confirm);
    }
    (s, running)
}

/// Stand in for Tico's answer once the runner says `s` is finishing (true: confirmed; false: it had been canceled).
fn answer_finishing(s: &Arc<Session>, confirm: bool) {
    let s3 = s.clone();
    std::thread::spawn(move || {
        let until = Instant::now() + Duration::from_secs(15);
        while state(&s3).0 != "finishing" && s3.live() && Instant::now() < until {
            std::thread::sleep(Duration::from_millis(20));
        }
        if state(&s3).0 == "finishing" {
            if confirm {
                s3.confirmed.store(true, Ordering::SeqCst)
            } else {
                s3.canceled.store(true, Ordering::SeqCst)
            }
        }
    });
}

#[test]
fn sign_out_and_switch_account_on_the_computers_own_codex_login() {
    const CHILD: &str = "TICO_TEST_SIGN_OUT";
    let Some(root) = std::env::var_os(CHILD).map(std::path::PathBuf::from) else {
        // A process of its own: PATH, HOME and CODEX_HOME point at a stand-in CLI and a scratch home.
        let root =
            std::env::temp_dir().join(format!("tico-sign-out-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(root.join("bin")).unwrap();
        std::fs::write(root.join("bin/codex"), FAKE_CODEX).unwrap();
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(
            root.join("bin/codex"),
            std::fs::Permissions::from_mode(0o755),
        )
        .unwrap();
        let path = format!("{}:/usr/bin:/bin", root.join("bin").display());
        let out = Command::new(std::env::current_exe().unwrap())
            .args([
                "--exact",
                "login::tests::sign_out_and_switch_account_on_the_computers_own_codex_login",
                "--nocapture",
            ])
            .env(CHILD, &root)
            .env("PATH", path)
            .env("HOME", &root)
            .env("CODEX_HOME", root.join("codex"))
            .env_remove(crate::isolation::UID_ENV)
            .env_remove(crate::isolation::GID_ENV)
            .env_remove("OPENAI_API_KEY")
            .output()
            .unwrap();
        std::fs::remove_dir_all(&root).ok();
        let said = String::from_utf8_lossy(&out.stdout);
        assert!(
            out.status.success() && said.contains("1 passed"),
            "{said}{}",
            String::from_utf8_lossy(&out.stderr)
        );
        return;
    };
    std::fs::create_dir_all(root.join("projects/secrets")).unwrap();
    std::fs::create_dir_all(root.join("codex")).unwrap();
    let path = root.join("runner.json");
    std::fs::write(&path, json!({"url": "http://127.0.0.1:9", "token": "t", "runner_id": "r1", "projects_dir": root.join("projects")}).to_string()).unwrap();
    let config = Config::load(&path).unwrap();
    let client = crate::client::Client::new(&config.url(), &config.token(), 1, 0).unwrap();
    let runner = Arc::new(Runner::new(
        config.clone(),
        client,
        crate::state::State::open(&root.join("state")).unwrap(),
    ));
    let auth = root.join("codex/auth.json");
    let team = root
        .join("projects/secrets")
        .join(crate::signin::TEAM_KEYS_FILE);
    let sides = || {
        std::fs::read_dir(root.join("codex"))
            .unwrap()
            .flatten()
            .filter(|e| e.file_name().to_string_lossy().starts_with(".tico-switch-"))
            .count()
    };

    // Sign out: the login and the company's key this computer held are gone, and it is marked signed out.
    std::fs::write(&auth, "old\n").unwrap();
    std::fs::write(&team, "OPENAI_API_KEY=sk-team-0123456789\n").unwrap();
    let out = session("sign_out");
    run_sign_out(out.clone(), runner.clone(), config.clone());
    assert_eq!(state(&out).0, "signed_out", "{:?}", state(&out));
    assert!(
        !auth.exists()
            && runner.sign_in.signed_out("codex")
            && runner.sign_in.headless_secret("codex").is_none()
    );
    assert!(!std::fs::read_to_string(&team)
        .unwrap()
        .contains("OPENAI_API_KEY"));

    // A browser sign-in is a person signing in again: the mark goes.
    let back = session("sign_in");
    run_session(
        back.clone(),
        runner.clone(),
        config.clone(),
        Duration::from_secs(20),
    );
    assert_eq!(state(&back).0, "signed_in", "{:?}", state(&back));
    assert!(!runner.sign_in.signed_out("codex"));

    // A logout that did not take: failed, and not left marked signed out.
    std::fs::write(root.join("stuck"), "").unwrap();
    let stuck = session("sign_out");
    run_sign_out(stuck.clone(), runner.clone(), config.clone());
    assert_eq!(
        state(&stuck),
        (
            "failed".into(),
            "The logout finished but codex is still signed in".into()
        )
    );
    assert!(auth.exists() && !runner.sign_in.signed_out("codex"));
    std::fs::remove_file(root.join("stuck")).unwrap();

    // Switch account: signed in on the side, then, once Tico confirms, put in place; the side home is gone.
    std::fs::write(&auth, "old\n").unwrap();
    let (switch, running) = switch_with(&runner, &config, Some(true));
    running.join().unwrap();
    assert_eq!(state(&switch).0, "signed_in", "{:?}", state(&switch));
    assert_eq!(std::fs::read_to_string(&auth).unwrap(), "new\n");
    assert_eq!(sides(), 0);

    // Nothing moves before Tico confirms: a switch Tico says was canceled meanwhile keeps the old login.
    std::fs::write(&auth, "old\n").unwrap();
    let (refused, running) = switch_with(&runner, &config, Some(false));
    running.join().unwrap();
    assert_eq!(state(&refused).0, "cancelled", "{:?}", state(&refused));
    assert_eq!(std::fs::read_to_string(&auth).unwrap(), "old\n");
    assert_eq!(sides(), 0);

    // A cancel that arrives while the new login is being checked on the side wins too.
    std::fs::write(root.join("hold-probe"), "").unwrap();
    let (late, running) = switch_with(&runner, &config, Some(true));
    wait_for(|| root.join("probing").exists());
    late.canceled.store(true, Ordering::SeqCst);
    std::fs::write(root.join("release"), "").unwrap();
    running.join().unwrap();
    assert_eq!(state(&late).0, "cancelled", "{:?}", state(&late));
    assert_eq!(std::fs::read_to_string(&auth).unwrap(), "old\n");
    assert_eq!(sides(), 0);
    for f in ["hold-probe", "probing", "release"] {
        std::fs::remove_file(root.join(f)).unwrap();
    }

    // The new login, once in place, does not work: the old one goes back.
    std::fs::write(root.join("refuse"), "").unwrap();
    let (broken, running) = switch_with(&runner, &config, Some(true));
    running.join().unwrap();
    assert_eq!(state(&broken).0, "failed");
    assert!(
        state(&broken).1.contains("the old one is back"),
        "{:?}",
        state(&broken)
    );
    assert_eq!(std::fs::read_to_string(&auth).unwrap(), "old\n");
    assert_eq!(sides(), 0);
    let notes = std::fs::read_dir(SideNote::folder(&config.state_dir()));
    assert_eq!(
        notes.unwrap().count(),
        0,
        "nothing for the next start to undo"
    );
    std::fs::remove_file(root.join("refuse")).unwrap();

    // Use the shared key: a computer login a person signed out takes the company's key again.
    std::fs::write(&auth, "old\n").unwrap();
    run_sign_out(session("sign_out"), runner.clone(), config.clone());
    assert!(runner.sign_in.signed_out("codex"));
    let shared = session("use_shared_key");
    let mut logins = Logins::default();
    logins.begin(
        &runner,
        &json!({"id": shared.id, "runtime": "codex", "kind": "use_shared_key"}),
    );
    assert_eq!(state(&logins.sessions[&shared.id]).0, "done");
    assert!(!runner.sign_in.signed_out("codex"));
    std::fs::write(&auth, "old\n").unwrap();

    // Two login files, and the second cannot be moved in: the first is put back, so the old login is whole.
    let (home, side) = (root.join("multi/home"), root.join("multi/side"));
    std::fs::create_dir_all(&home).unwrap();
    std::fs::create_dir_all(side.join("sub")).unwrap();
    std::fs::write(home.join("a.json"), "old-a").unwrap();
    std::fs::write(home.join("sub"), "a file where a folder should be").unwrap();
    std::fs::write(side.join("a.json"), "new-a").unwrap();
    std::fs::write(side.join("sub/b.json"), "new-b").unwrap();
    let env: Env = std::env::vars().collect();
    let files = vec!["a.json".to_string(), "sub/b.json".to_string()];
    let err = adopt_files(&files, &home, &side, &env)
        .err()
        .expect("the second move fails");
    assert!(err.contains("so the old one stays"), "{err}");
    assert_eq!(
        std::fs::read_to_string(home.join("a.json")).unwrap(),
        "old-a"
    );
    // And a whole move undone: the old file back, the new one that had no old one gone.
    std::fs::remove_file(home.join("sub")).unwrap();
    let moved = adopt_files(&files, &home, &side, &env).unwrap();
    assert_eq!(
        std::fs::read_to_string(home.join("sub/b.json")).unwrap(),
        "new-b"
    );
    restore(&moved, &env).unwrap();
    assert_eq!(
        std::fs::read_to_string(home.join("a.json")).unwrap(),
        "old-a"
    );
    assert!(!home.join("sub/b.json").exists());

    // A kind this runner does not know is refused, and nothing runs or changes.
    let runs = std::fs::read_to_string(root.join("runs")).unwrap_or_default();
    let mut logins = Logins::default();
    logins.begin(
        &runner,
        &json!({"id": "lnew", "runtime": "codex", "kind": "rename_account"}),
    );
    let unknown = logins.sessions["lnew"].clone();
    assert_eq!(
        state(&unknown),
        (
            "failed".into(),
            "Update this computer's runner to rename account".into()
        )
    );
    std::thread::sleep(Duration::from_millis(300));
    assert_eq!(
        std::fs::read_to_string(root.join("runs")).unwrap_or_default(),
        runs,
        "a CLI ran for an unknown kind"
    );
    assert_eq!(std::fs::read_to_string(&auth).unwrap(), "old\n");

    // A switch canceled partway leaves the old login exactly as it was.
    std::fs::write(&auth, "old\n").unwrap();
    std::fs::write(root.join("slow"), "").unwrap();
    let canceled = session("switch");
    let (s2, r2, c2) = (canceled.clone(), runner.clone(), config.clone());
    let running = std::thread::spawn(move || run_session(s2, r2, c2, Duration::from_secs(20)));
    let until = Instant::now() + Duration::from_secs(10);
    while state(&canceled).0 != "waiting" && Instant::now() < until {
        std::thread::sleep(Duration::from_millis(50));
    }
    assert_eq!(sides(), 1, "the switch signs in on the side");
    canceled.canceled.store(true, Ordering::SeqCst);
    running.join().unwrap();
    assert_eq!(state(&canceled).0, "cancelled");
    assert_eq!(std::fs::read_to_string(&auth).unwrap(), "old\n");
    assert_eq!(sides(), 0);
}

/// A Tico that answers the model key fetch with `reply`. Each request line is kept.
fn key_server(
    rt: &tokio::runtime::Runtime,
) -> (String, Arc<Mutex<String>>, Arc<Mutex<Vec<String>>>) {
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    let listener = rt
        .block_on(tokio::net::TcpListener::bind("127.0.0.1:0"))
        .unwrap();
    let url = format!("http://127.0.0.1:{}", listener.local_addr().unwrap().port());
    let (reply, seen) = (
        Arc::new(Mutex::new(String::new())),
        Arc::new(Mutex::new(vec![])),
    );
    let (answer, heard) = (reply.clone(), seen.clone());
    rt.spawn(async move {
        while let Ok((mut sock, _)) = listener.accept().await {
            let mut buf = vec![0u8; 8192];
            let n = sock.read(&mut buf).await.unwrap_or(0);
            let line = String::from_utf8_lossy(&buf[..n]).lines().next().unwrap_or_default().to_string();
            let body = answer.lock().unwrap().clone();
            heard.lock().unwrap().push(line);
            let reply = format!("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}", body.len());
            let _ = sock.write_all(reply.as_bytes()).await;
            let _ = sock.shutdown().await;
        }
    });
    (url, reply, seen)
}

#[test]
fn a_key_cleared_in_the_app_comes_off_the_computers_own_codex_login() {
    let _guard = crate::readiness::probe_tests::PATH_LOCK.blocking_lock();
    const CHILD: &str = "TICO_TEST_MODEL_KEYS";
    let Some(root) = std::env::var_os(CHILD).map(std::path::PathBuf::from) else {
        // A process of its own: PATH, HOME and CODEX_HOME point at a stand-in CLI and a scratch home.
        let root =
            std::env::temp_dir().join(format!("tico-model-keys-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(root.join("bin")).unwrap();
        std::fs::write(root.join("bin/codex"), FAKE_CODEX).unwrap();
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(
            root.join("bin/codex"),
            std::fs::Permissions::from_mode(0o755),
        )
        .unwrap();
        let path = format!("{}:/usr/bin:/bin", root.join("bin").display());
        let out = Command::new(std::env::current_exe().unwrap())
            .args([
                "--exact",
                "login::tests::a_key_cleared_in_the_app_comes_off_the_computers_own_codex_login",
                "--nocapture",
            ])
            .env(CHILD, &root)
            .env("PATH", path)
            .env("HOME", &root)
            .env("CODEX_HOME", root.join("codex"))
            .env_remove(crate::isolation::UID_ENV)
            .env_remove(crate::isolation::GID_ENV)
            .env_remove("OPENAI_API_KEY")
            .output()
            .unwrap();
        std::fs::remove_dir_all(&root).ok();
        let said = String::from_utf8_lossy(&out.stdout);
        assert!(
            out.status.success() && said.contains("1 passed"),
            "{said}{}",
            String::from_utf8_lossy(&out.stderr)
        );
        return;
    };
    use crate::signin::{read_env, COMPUTER_KEYS_FILE, HAND_KEYS_FILE, TEAM_KEYS_FILE};
    let rt = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(2)
        .enable_all()
        .build()
        .unwrap();
    let (url, reply, seen) = key_server(&rt);
    let fetches = || seen.lock().unwrap().len();
    let secrets = root.join("projects/secrets");
    std::fs::create_dir_all(&secrets).unwrap();
    std::fs::create_dir_all(root.join("codex")).unwrap();
    let path = root.join("runner.json");
    std::fs::write(
        &path,
        json!({"url": url, "token": "t", "runner_id": "r1", "projects_dir": root.join("projects")})
            .to_string(),
    )
    .unwrap();
    let config = Config::load(&path).unwrap();
    let client = crate::client::Client::new(&config.url(), &config.token(), 5, 0).unwrap();
    let runner = Arc::new(Runner::new(
        config.clone(),
        client,
        crate::state::State::open(&root.join("state")).unwrap(),
    ));
    let sign = &runner.sign_in;
    let (auth, runs) = (root.join("codex/auth.json"), root.join("runs"));
    let (computer, hand, team) = (
        secrets.join(COMPUTER_KEYS_FILE),
        secrets.join(HAND_KEYS_FILE),
        secrets.join(TEAM_KEYS_FILE),
    );
    let key_logins = || {
        std::fs::read_to_string(&runs)
            .unwrap_or_default()
            .lines()
            .filter(|l| *l == "login --with-api-key")
            .count()
    };
    let cleared = r#"{"credentials":[],"signed_out":true,"clear_key":true}"#;

    // Cleared in the app: every copy of the key on this computer goes, and the login it made; the terminal's other
    // lines stay.
    std::fs::write(
        &hand,
        "OPENAI_API_KEY=sk-hand-0123456789\nKEEP=me\n# a note\n",
    )
    .unwrap();
    std::fs::write(&computer, "OPENAI_API_KEY=sk-mine-0123456789\n").unwrap();
    std::fs::write(&team, "OPENAI_API_KEY=sk-team-0123456789\n").unwrap();
    std::fs::write(&auth, "apikey sk-mine-0123456789\n").unwrap();
    *reply.lock().unwrap() = cleared.into();
    sign.refresh_now("codex");
    assert!(rt.block_on(sign.team_model_keys(&runner.client, "codex")));
    assert!(!auth.exists(), "the login the key made is logged out");
    assert_eq!(
        std::fs::read_to_string(&hand).unwrap(),
        "KEEP=me\n# a note\n"
    );
    assert!(
        !read_env(&computer).contains_key("OPENAI_API_KEY")
            && !read_env(&team).contains_key("OPENAI_API_KEY")
    );
    // Nothing signs it back in: not the next fetch, not a company key that reappears, not the key login, not a restart.
    *reply.lock().unwrap() = r#"{"credentials":[{"env":"OPENAI_API_KEY","value":"sk-team-0123456789","source":"shared"}]}"#.into();
    let fetched = fetches();
    sign.refresh_now("codex");
    assert!(!rt.block_on(sign.team_model_keys(&runner.client, "codex")));
    assert_eq!(
        fetches(),
        fetched,
        "the shared key was fetched after the key was cleared"
    );
    std::fs::write(&team, "OPENAI_API_KEY=sk-team-0123456789\n").unwrap();
    assert!(sign.headless_secret("codex").is_none());
    let before = key_logins();
    assert!(!rt.block_on(sign.key_login("codex", &root.join("bin/codex"))));
    assert_eq!(
        key_logins(),
        before,
        "a key login ran after the key was cleared"
    );
    let restarted = crate::signin::SignIn::new(&root.join("projects"));
    assert!(restarted.signed_out("codex") && restarted.headless_secret("codex").is_none());
    std::fs::remove_file(&team).unwrap();

    // A browser login is not the key's: clearing the key leaves it signed in.
    sign.unmark_signed_out("codex").unwrap();
    std::fs::write(&computer, "OPENAI_API_KEY=sk-mine-0123456789\n").unwrap();
    std::fs::write(&auth, "old\n").unwrap();
    *reply.lock().unwrap() = cleared.into();
    sign.refresh_now("codex");
    assert!(rt.block_on(sign.team_model_keys(&runner.client, "codex")));
    assert_eq!(std::fs::read_to_string(&auth).unwrap(), "old\n");
    assert!(sign.signed_out("codex") && !read_env(&computer).contains_key("OPENAI_API_KEY"));

    // Its own key deleted in Credentials with no shared key behind it: the login that key made stops working here. From
    // here the CLI words a key login as Codex 0.180 does.
    let words = root.join("key-words");
    std::fs::write(&words, NEW_KEY_WORDS).unwrap();
    sign.unmark_signed_out("codex").unwrap();
    std::fs::write(&computer, "OPENAI_API_KEY=sk-mine-0123456789\n").unwrap();
    std::fs::write(&auth, "apikey sk-mine-0123456789\n").unwrap();
    assert_eq!(
        sign.key_source("codex"),
        Some(("OPENAI_API_KEY".into(), "computer"))
    );
    sign.refresh_now("codex");
    assert!(rt.block_on(sign.team_model_keys(&runner.client, "codex")));
    assert!(
        !auth.exists()
            && sign.headless_secret("codex").is_none()
            && !read_env(&computer).contains_key("OPENAI_API_KEY")
    );
    let codex = root.join("bin/codex").display().to_string();
    assert!(
        !signed_in("codex", &codex, &key_cli("codex").unwrap().1, false).0,
        "the deleted key's login still works"
    );

    // Cleared in the app while this computer was away: the next fetch clears it here, and none follows.
    sign.unmark_signed_out("codex").unwrap();
    std::fs::write(&team, "OPENAI_API_KEY=sk-team-0123456789\n").unwrap();
    std::fs::write(&auth, "apikey sk-team-0123456789\n").unwrap();
    let fetched = fetches();
    assert!(rt.block_on(sign.team_model_keys(&runner.client, "codex")));
    assert_eq!(fetches(), fetched + 1);
    assert!(sign.signed_out("codex") && sign.headless_secret("codex").is_none());
    assert!(!read_env(&team).contains_key("OPENAI_API_KEY") && !auth.exists());
    sign.refresh_now("codex");
    assert!(!rt.block_on(sign.team_model_keys(&runner.client, "codex")));
    let before = key_logins();
    assert!(!rt.block_on(sign.key_login("codex", &root.join("bin/codex"))));
    assert_eq!((fetches(), key_logins()), (fetched + 1, before));

    // A key from the app signs the CLI in, and one replaced there replaces that login, in either wording.
    sign.unmark_signed_out("codex").unwrap();
    for (said, keys) in [
        (OLD_KEY_WORDS, ["sk-one-0123456789", "sk-two-0123456789"]),
        (NEW_KEY_WORDS, ["sk-three-0123456789", "sk-four-0123456789"]),
    ] {
        std::fs::write(&words, said).unwrap();
        std::fs::remove_file(&auth).ok();
        for key in keys {
            *reply.lock().unwrap() = json!({"credentials": [{"env": "OPENAI_API_KEY", "value": key, "source": "computer"}]}).to_string();
            sign.refresh_now("codex");
            let row = rt.block_on(crate::readiness::runtime_readiness(
                "codex",
                sign,
                &runner.client,
                &[],
                None,
            ));
            assert_eq!(
                (&row["authenticated"], &row["detail"]),
                (&json!("ready"), &json!("Signed in with an API key")),
                "{said}"
            );
            assert_eq!(
                std::fs::read_to_string(&auth).unwrap(),
                format!("apikey {key}\n")
            );
            let shown = json!(row).to_string();
            assert!(
                !shown.contains(key) && !shown.contains("bcdef"),
                "part of the key is reported: {shown}"
            );
        }
    }

    // Restart with no choices yet. Even a key already on disk must not run the CLI.
    std::fs::remove_file(&auth).unwrap();
    std::fs::remove_file(&computer).unwrap();
    let sign = crate::signin::SignIn::new(&root.join("projects"));
    let disabled = || Some(std::collections::HashSet::from([String::from("codex")]));
    let fetch = || rt.block_on(sign.team_model_keys(&runner.client, "codex"));
    let login = || rt.block_on(sign.key_login("codex", &root.join("bin/codex")));
    let before = key_logins();
    let offered = r#"{"credentials":[{"env":"OPENAI_API_KEY","value":"sk-policy-0123456789","source":"computer"}]}"#;
    *reply.lock().unwrap() = offered.into();
    sign.set_key_policy(None);
    let pending = fetches();
    assert!(!fetch());
    assert_eq!(fetches(), pending);
    assert!(!computer.exists());
    std::fs::write(&team, "OPENAI_API_KEY=sk-cached-0123456789\nKEEP=me\n").unwrap();
    assert!(!login());

    // Off still permits revocation. An empty list removes the cached key alone.
    sign.set_key_policy(disabled());
    assert!(!login());
    assert_eq!(key_logins(), before);
    assert!(!auth.exists());
    *reply.lock().unwrap() = r#"{"credentials":[]}"#.into();
    sign.refresh_now("codex");
    assert!(fetch());
    assert!(!read_env(&team).contains_key("OPENAI_API_KEY"));
    assert_eq!(read_env(&team)["KEEP"], "me");

    // The hub sees the request while off. Switching on must bypass the retry delay.
    *reply.lock().unwrap() = offered.into();
    sign.refresh_now("codex");
    let fetched = fetches();
    assert!(!fetch());
    assert_eq!(fetches(), fetched + 1);
    assert!(!computer.exists());
    sign.set_key_policy(Some(Default::default()));
    assert!(fetch());
    assert_eq!(fetches(), fetched + 2);
    assert_eq!(
        read_env(&computer)["OPENAI_API_KEY"],
        "sk-policy-0123456789"
    );
    assert!(login());
    assert_eq!(key_logins(), before + 1);
    assert!(auth.exists());

    // Explicit clear also logs out the key while the command is off.
    sign.set_key_policy(disabled());
    *reply.lock().unwrap() = cleared.into();
    sign.refresh_now("codex");
    assert!(fetch());
    assert!(sign.signed_out("codex") && !auth.exists());
    assert!(!read_env(&computer).contains_key("OPENAI_API_KEY"));
    assert_eq!(key_logins(), before + 1);
}

#[test]
fn remove_waits_for_tico_runs_alone_on_the_subscription_and_keeps_a_login_it_cannot_check() {
    const CHILD: &str = "TICO_TEST_REMOVE";
    let Some(root) = std::env::var_os(CHILD).map(std::path::PathBuf::from) else {
        // A process of its own: the stand-in codex is the only CLI on PATH, so Claude Code cannot be checked.
        let root =
            std::env::temp_dir().join(format!("tico-remove-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(root.join("bin")).unwrap();
        std::fs::write(root.join("bin/codex"), FAKE_CODEX).unwrap();
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(
            root.join("bin/codex"),
            std::fs::Permissions::from_mode(0o755),
        )
        .unwrap();
        let path = format!("{}:/usr/bin:/bin", root.join("bin").display());
        let out = Command::new(std::env::current_exe().unwrap())
            .args(["--exact", "login::tests::remove_waits_for_tico_runs_alone_on_the_subscription_and_keeps_a_login_it_cannot_check", "--nocapture"])
            .env(CHILD, &root).env("PATH", path).env("HOME", &root).env_remove("CODEX_HOME")
            .env_remove(crate::isolation::UID_ENV).env_remove(crate::isolation::GID_ENV)
            .env_remove("OPENAI_API_KEY").output().unwrap();
        std::fs::remove_dir_all(&root).ok();
        let said = String::from_utf8_lossy(&out.stdout);
        assert!(
            out.status.success() && said.contains("1 passed"),
            "{said}{}",
            String::from_utf8_lossy(&out.stderr)
        );
        return;
    };
    let path = root.join("runner.json");
    std::fs::write(&path, json!({"url": "http://127.0.0.1:9", "token": "t", "runner_id": "r1", "projects_dir": root.join("projects")}).to_string()).unwrap();
    let config = Config::load(&path).unwrap();
    let client = crate::client::Client::new(&config.url(), &config.token(), 1, 0).unwrap();
    let runner = Arc::new(Runner::new(
        config.clone(),
        client,
        crate::state::State::open(&root.join("state")).unwrap(),
    ));
    crate::profiles::add_profile(&config, "work").unwrap();
    let folder = root.join("profiles/work");
    let (codex, claude) = (
        folder.join("codex/auth.json"),
        folder.join("claude/.claude.json"),
    );
    std::fs::write(&codex, "work\n").unwrap();
    std::fs::write(&claude, "{}").unwrap();
    let listed = || {
        Config::load(&path).unwrap().data["profiles"]
            .get("work")
            .is_some()
    };
    let logouts = || {
        std::fs::read_to_string(root.join("runs"))
            .unwrap_or_default()
            .matches("logout")
            .count()
    };
    let remove = |server: bool| {
        let s = Session::new(
            &json!({"id": format!("l{}", uuid::Uuid::new_v4().simple()), "runtime": "codex", "kind": "remove", "profile": "work"}),
        );
        // As the relay hands it over: runner.json read again, with the profile `add_profile` wrote.
        let (s2, r2, c2) = (s.clone(), runner.clone(), Config::load(&path).unwrap());
        let running = std::thread::spawn(move || run_remove(s2, r2, c2));
        wait_for(|| state(&s).0 == "finishing" || !s.live());
        if server {
            s.confirmed.store(true, Ordering::SeqCst)
        } else {
            s.canceled.store(true, Ordering::SeqCst)
        }
        running.join().unwrap();
        state(&s)
    };

    // Tico refuses at the commit point (a bot came onto it): nothing is signed out or deleted.
    let refused = remove(false);
    assert_eq!(refused.0, "cancelled", "{refused:?}");
    assert!(codex.exists() && claude.exists() && listed() && logouts() == 0);

    // Claude Code's login files are there but it cannot be checked (not installed here): Codex's login goes,
    // the subscription and Claude Code's login stay.
    let kept = remove(true);
    assert_eq!(
        kept,
        (
            "done".into(),
            "codex signed out of work; it stays on this computer for Claude Code".into()
        )
    );
    assert!(!codex.exists() && claude.exists() && listed());

    // While a removal runs nothing else starts on that subscription, and it does not start while something does.
    let mut logins = Logins::default();
    let held = Session::new(
        &json!({"id": "lheld", "runtime": "claude", "kind": "sign_in", "profile": "work"}),
    );
    logins.sessions.insert(held.id.clone(), held);
    logins.begin(
        &runner,
        &json!({"id": "lrm", "runtime": "codex", "kind": "remove", "profile": "work"}),
    );
    assert_eq!(
        state(&logins.sessions["lrm"]),
        (
            "failed".into(),
            "Something else is running on work; try again when it ends".into()
        )
    );
    let mut logins = Logins::default();
    let held = Session::new(
        &json!({"id": "lheld", "runtime": "codex", "kind": "remove", "profile": "work"}),
    );
    logins.sessions.insert(held.id.clone(), held);
    // A named subscription never signs in any more: one login per tool per computer.
    logins.begin(
        &runner,
        &json!({"id": "lin", "runtime": "claude", "kind": "sign_in", "profile": "work"}),
    );
    assert!(state(&logins.sessions["lin"])
        .1
        .starts_with("Each computer has one login per AI tool"));
    assert!(claude.exists() && listed());

    // Every other tool surely signed out: the subscription leaves runner.json and its folder goes.
    std::fs::remove_file(&claude).unwrap();
    std::fs::write(&codex, "work\n").unwrap();
    assert_eq!(remove(true), ("done".into(), "Removed work".into()));
    assert!(!folder.exists() && !listed());
}

#[test]
fn device_code_and_link_are_read_and_secrets_scrubbed() {
    let raw = "\x1b[1mWelcome\x1b[0m\r\nOpen this link\r\n  https://auth.openai.com/codex/device \r\nEnter this one-time code\r\n   ABCD-1234\r\n\
               access_token: abcdefghijklmnop\r\nsk-proj-aaaaaaaaaaaaaaaa here\r\nspinner\r\n";
    let (url, code, lines, prompt) = parse(raw, "");
    assert_eq!(url, "https://auth.openai.com/codex/device");
    assert_eq!(code, "ABCD-1234");
    assert!(!prompt);
    assert!(lines.contains(&"[link]".to_string()));
    assert!(lines.iter().any(|l| l == "[redacted]"), "{lines:?}");
    assert!(lines.iter().any(|l| l == "[redacted] here"), "{lines:?}");
    assert!(!lines.iter().any(|l| l.contains("abcdefghijklmnop")));
}

#[test]
fn osc8_link_wins_and_typed_code_is_hidden() {
    let raw = "\x1b]8;;https://claude.ai/oauth/authorize?code=true\x07Sign in\x1b]8;;\x07\r\nPaste code here if prompted >\r\nsecretcode12345 typed\r\n";
    let (url, _, lines, prompt) = parse(raw, "secretcode12345");
    assert_eq!(url, "https://claude.ai/oauth/authorize?code=true");
    assert!(prompt);
    assert!(!lines.iter().any(|l| l.contains("secretcode")));
}

#[test]
fn an_echoed_typed_code_is_never_reported_as_the_device_code() {
    // A CLI that draws the pasted code on its prompt line: the typed value holds a device-code-shaped piece.
    let typed = "WXYZ-9876abcdefgh#state";
    let raw = format!("Paste code here if prompted > {typed}\r\nSigning in...\r\n");
    let (_, code, lines, _) = parse(&raw, typed);
    assert_eq!(code, "", "{lines:?}");
    assert!(!lines.iter().any(|l| l.contains("WXYZ")), "{lines:?}");
    // The device code the CLI itself shows is still read.
    let raw = format!("Enter this code: ABCD-1234\r\nPaste code here if prompted > {typed}\r\n");
    assert_eq!(parse(&raw, typed).1, "ABCD-1234");
}

/// A finished login asks for a probe, whatever its verdict, once its action has run (finding 1): a sign-out's logout
/// and a named profile's removal are read again after they finish, not before.
#[tokio::test]
async fn a_finished_login_asks_for_a_probe_whatever_the_verdict() {
    let root = std::env::temp_dir().join(format!("tico-finish-{}", uuid::Uuid::new_v4().simple()));
    std::fs::create_dir_all(root.join("projects")).unwrap();
    let data = json!({"projects_dir": root.join("projects").display().to_string()})
        .as_object()
        .unwrap()
        .clone();
    let config = Config {
        path: std::path::PathBuf::new(),
        data,
    };
    let client = crate::client::Client::new("http://127.0.0.1:9", "t", 1, 0).unwrap();
    let runner = Runner::new(
        config,
        client,
        crate::state::State::open(&root.join("state")).unwrap(),
    );
    for (state, message) in [
        ("signed_out", "Signed out"),
        ("failed", "The logout did not finish"),
    ] {
        let before = crate::readiness::requests();
        session("sign_out").finish(state, message, &runner, "");
        assert!(
            crate::readiness::requests() > before,
            "{state} asks for a probe"
        );
    }
    std::fs::remove_dir_all(root).unwrap();
}
