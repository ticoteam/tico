//! `tico-runner`: the Tico local runner. launchd and systemd units that start `python -m runner_support run` reach it
//! through runner_support/engine.py. It keeps the registration file, state directory, lock and outbox, and registers and checks this
//! computer itself (`enroll`, `adopt`, `doctor`, crate::commands).

// A turn's failure carries its whole report, and the caches key on tuples: both read better as they are.
#![allow(clippy::result_large_err, clippy::type_complexity)]
// baseline, remove as fixed
#![allow(clippy::assertions_on_constants)]
#![allow(clippy::bool_assert_comparison)]
#![allow(clippy::cloned_ref_to_slice_refs)]
#![allow(clippy::collapsible_if)]
#![allow(clippy::manual_contains)]
#![allow(clippy::manual_unwrap_or_default)]
#![allow(clippy::nonminimal_bool)]
#![allow(clippy::needless_borrow)]
#![allow(clippy::single_match)]
#![allow(clippy::too_many_arguments)]
#![allow(clippy::unnecessary_cast)]
#![allow(clippy::unnecessary_lazy_evaluations)]
#![allow(clippy::useless_conversion)]
#![allow(clippy::useless_format)]

mod accounts;
mod afterwatch;
mod agy_usage;
mod backlog;
mod bot_files;
mod browser;
mod browser_exit;
mod capture;
mod checkout_groups;
mod claude_login;
mod cli_compat;
#[cfg(test)]
mod cli_contract;
mod client;
mod cloud_machine;
mod codex_plans;
mod commands;
mod company_skills;
mod config;
mod continuity;
mod credential_imports;
mod credential_migration;
mod declared_access;
mod device_id;
mod disk_clean;
mod drain;
mod drive;
mod env;
mod events;
mod execute;
mod fallback;
mod fetch_fresh;
mod fetchrepo;
mod files_publish;
mod flight;
mod follow;
#[cfg(test)]
mod fv_trace;
mod gateway_relay;
mod gitcred;
mod gitlocks;
mod gitrun;
#[cfg(test)]
mod gittests;
mod goals;
mod harness_tools;
mod hosts;
mod idle_load;
mod instructions;
mod isolation;
mod job_probes;
mod job_repo;
mod job_user;
mod jobs;
mod keeper;
mod lanes;
mod lease;
mod lines;
mod lock;
mod login;
mod mail_retire;
mod manifest;
mod mcp;
mod model_exit;
mod model_subscriptions;
mod op;
mod open_files;
mod panics;
mod perbot;
mod perf;
mod pieces;
mod placement;
mod playbook;
mod pool_prompt;
mod product_files;
mod profiles;
mod prompt;
mod readiness;
mod readiness_extra;
mod reap;
mod redact;
mod regular_file;
mod relays;
mod repo_safety;
mod repositories;
mod run_diagnostics;
mod runner;
mod safegit;
mod sandbox;
mod screen;
#[cfg(target_os = "linux")]
mod searches;
mod session_sizes;
mod sessions;
mod sidejobs;
mod signin;
mod source_resume;
mod state;
mod subscription_refresh;
mod temp_names;
mod tls;
mod tool_relay;
mod turn_limits;
mod turn_sweep;
mod turn_users;
mod upload_pace;
mod util;
mod warm;
mod watchers;
mod wire;
mod worktrees;

use std::path::PathBuf;
use std::sync::Arc;

use clap::{Parser, Subcommand};

/// The source fingerprint of this build (build.rs; runner_support/engine.py `source_id`).
pub const BUILD_ID: &str = env!("TICO_BUILD_ID");

#[derive(Parser)]
#[command(name = "tico-runner", about = "Run this computer's Tico bots: the Rust runner", version = runner::RUNNER_VERSION)]
struct Cli {
    /// The registration file `enroll` wrote.
    #[arg(long, global = true)]
    config: Option<PathBuf>,
    #[command(subcommand)]
    command: Command,
}

#[derive(Subcommand)]
enum Command {
    /// Register this computer with a one-time enrollment code.
    Enroll {
        #[arg(long)]
        url: String,
        #[arg(long)]
        code_file: PathBuf,
        #[arg(long)]
        label: String,
        #[arg(long)]
        projects: PathBuf,
        /// Environment id this registration belongs to.
        #[arg(long, default_value = "")]
        environment: String,
    },
    /// Claim and run this computer's turns until stopped.
    Run,
    /// Print this registration's assignments and eligible bots.
    Status,
    /// Check assigned repositories and executables without running bots.
    Doctor,
    /// Move eligible bots to this computer.
    Adopt {
        #[arg(long)]
        team: Option<String>,
        #[arg(long)]
        bot: Vec<String>,
    },
    /// Subscription profiles: one provider login per directory.
    Profile {
        #[command(subcommand)]
        action: ProfileAction,
    },
    /// Read this computer's flight file (turn timings, slow heartbeats and git commands).
    Flight {
        #[command(subcommand)]
        action: FlightAction,
    },
    /// This computer's screen for the web app (Linux): on, off, or where it stands. Off unless turned on here.
    Screen {
        #[command(subcommand)]
        action: ScreenAction,
    },
    /// Git's credential helper for one turn (git runs it; not for people).
    GitCredential {
        #[arg(long)]
        socket: Option<String>,
        #[arg(long)]
        bot: Option<String>,
        /// git's verb: only `get` answers.
        action: Option<String>,
    },
    /// A task worktree inside a turn (`tico task worktree`; prints JSON, reads the turn's environment).
    Worktree {
        #[command(subcommand)]
        action: WorktreeAction,
    },
}

#[derive(Subcommand)]
enum WorktreeAction {
    /// Make (or resume, or verify) the task's worktree of a repository and run its setup.
    Add {
        repo: String,
        #[arg(long)]
        task: Option<String>,
    },
    /// Register a Git worktree already inside the team workspace.
    Attach {
        path: String,
        #[arg(long)]
        task: Option<String>,
    },
    /// Run (or retry) the setup of the task's worktree of a repository.
    Setup {
        repo: String,
        #[arg(long)]
        task: Option<String>,
    },
}

#[derive(Subcommand)]
enum FlightAction {
    /// Recent turns with their phase timings, the slowest phases, slow heartbeats and git commands.
    Summary {
        /// How far back: `90s`, `30m`, `1h`, `2d`.
        #[arg(long, default_value = "1h")]
        since: String,
        /// The folder holding flight.ndjson (default: this registration's state folder).
        #[arg(long)]
        dir: Option<PathBuf>,
    },
}

#[derive(Subcommand)]
enum ScreenAction {
    /// Offer a screen people can open from the web app (the hub's setting still decides who sees it).
    On,
    /// Stop the screen and close any open session.
    Off,
    /// Print whether it is on, what says so, and whether it can run here.
    Status,
}

/// `screen on|off|status`: the local lock in runner.json; a running runner follows it within seconds.
fn screen_main(action: ScreenAction, config: &mut config::Config) -> i32 {
    if let ScreenAction::On | ScreenAction::Off = action {
        let on = matches!(action, ScreenAction::On);
        config
            .data
            .insert("screen".into(), serde_json::Value::Bool(on));
        if let Err(e) = config.save() {
            fail(&e);
        }
    }
    let (on, source) = screen::lock(&config.path);
    let missing = if on { screen::missing_tools() } else { vec![] };
    let mut out = serde_json::json!({"screen": if on { "on" } else { "off" }, "set_by": source});
    if let Some(report) = screen::report(on, std::env::consts::OS, &missing, None, true) {
        out.as_object_mut()
            .unwrap()
            .extend(report.as_object().cloned().unwrap_or_default());
    }
    if source == "TICO_SCREEN" && !matches!(action, ScreenAction::Status) {
        out["note"] = serde_json::json!("TICO_SCREEN is set and wins over this setting");
    }
    if !missing.is_empty() && std::env::consts::OS == "linux" {
        out["note"] = serde_json::json!("Install xvfb x11vnc openbox (install.sh --screen does)");
    }
    println!("{}", serde_json::to_string_pretty(&out).unwrap_or_default());
    0
}

#[derive(Subcommand)]
enum ProfileAction {
    /// Make a profile (the first one added is the default).
    Add {
        name: String,
        /// Use the operator's own logins.
        #[arg(long)]
        share_operator: bool,
    },
    /// Print the profiles and the default (the computer's login).
    List,
    /// Sign the computer's login (its default profile) in to one runtime, interactively.
    Login { name: String, runtime: String },
}

/// `profile add|list|login` (runner_support/__main__.py profile_command): local to this computer, no network.
fn profile_main(action: ProfileAction, config: &mut config::Config) -> i32 {
    let result = match action {
        ProfileAction::Add {
            name,
            share_operator,
        } => profiles::command(config, "add", Some(&name), share_operator),
        ProfileAction::List => profiles::command(config, "list", None, false),
        ProfileAction::Login { name, runtime } => {
            let choices = harness_tools::profile_runtimes();
            if !choices.contains(&runtime) {
                fail(&format!(
                    "argument runtime: invalid choice: '{runtime}' (choose from {})",
                    choices.join(", ")
                ));
            }
            let entry = config
                .data
                .get("profiles")
                .and_then(|p| p.get(&name))
                .filter(|e| util::truthy(Some(e)))
                .cloned();
            let Some(entry) = entry else {
                fail("No such profile on this registration; add it with `profile add`")
            };
            // One login per tool per computer: only the computer's own (its default profile) signs in here.
            if config
                .data
                .get("default_profile")
                .map(util::text_of)
                .as_deref()
                != Some(name.as_str())
            {
                fail(&format!("Profile {name} is not this computer's login: each computer has one login per AI tool, used by all its bots; for a different account, add another runner"));
            }
            let profile = profiles::Profile::new(
                &name,
                &util::text_of(&entry["dir"]),
                util::truthy(entry.get("share_operator")),
            );
            if profile.share_operator {
                fail(&format!(
                    "Profile {name} shares the operator's own logins; sign in normally"
                ));
            }
            let home = profile.home(&runtime).unwrap_or_default();
            let command = profiles::login_command(&runtime).unwrap_or_default();
            if command.is_empty() && harness_tools::caps(&runtime).api_keys == "bot" {
                let key = harness_tools::api_key_env(&runtime)
                    .into_iter()
                    .next()
                    .unwrap_or_default();
                let name = harness_tools::name_for(&runtime);
                println!("{name} authenticates with an API key, not an interactive login: save {key} in Library > Apps and grant it to the bot. This profile's {name} sessions live in {}.", home.display());
                return 0;
            }
            if command.is_empty()
                || env::which(&command[0], &std::env::var("PATH").unwrap_or_default()).is_none()
            {
                fail(&format!(
                    "{} is not on PATH",
                    command.first().unwrap_or(&runtime)
                ));
            }
            println!(
                "Signing in to {runtime} for profile {name} in {}",
                home.display()
            );
            // Interactive on purpose: the CLI owns the browser flow and prints its own instructions.
            let status = std::process::Command::new(&command[0])
                .args(&command[1..])
                .env_clear()
                // The manifest's [env] too: the CLI's own settings for the runner's logins and probes.
                .envs(profile.login_environment(&runtime, &std::env::vars().collect()))
                .status();
            return status.ok().and_then(|s| s.code()).unwrap_or(1);
        }
    };
    match result {
        Ok(text) => {
            println!("{text}");
            0
        }
        Err(e) => fail(&e),
    }
}

fn flight_summary(dir: &std::path::Path, since: &str) -> i32 {
    let Some(seconds) = flight::parse_since(since) else {
        fail(&format!(
            "argument --since: not a duration: '{since}' (e.g. 30m, 1h, 2d)"
        ))
    };
    print!("{}", flight::summary(dir, seconds, util::epoch_s()));
    0
}

fn fail(message: &str) -> ! {
    eprintln!("usage: tico-runner [--config CONFIG] {{enroll,run,status,doctor,adopt,profile,flight,screen}}\ntico-runner: error: {message}");
    std::process::exit(2)
}

/// Keep one heap (arena) in glibc's allocator. By default it makes one for almost every thread, up to eight a CPU, and
/// memory freed in one is not used by the others. At 20 to 30 turns at once a single heap holds about 3 MiB less and
/// delays no text and no start. The release builds for Linux use musl, which has no arenas, so this is only for a
/// runner built against glibc. A call and not `MALLOC_ARENA_MAX`, which the programs a turn starts would inherit.
#[cfg(all(target_os = "linux", target_env = "gnu"))]
fn cap_arenas() {
    // SAFETY: called before any other thread exists; it only sets a limit inside the allocator.
    unsafe { libc::mallopt(libc::M_ARENA_MAX, 1) };
}

fn main() {
    #[cfg(all(target_os = "linux", target_env = "gnu"))]
    cap_arenas();
    // A turn's `gh` is this binary under that name (gitcred::shim_dir).
    let argv: Vec<String> = std::env::args().collect();
    if argv
        .first()
        .and_then(|a| std::path::Path::new(a).file_name())
        .is_some_and(|n| n == "gh")
    {
        std::process::exit(gitcred::gh_main(argv[1..].to_vec()));
    }
    if argv.get(1).is_some_and(|a| a == reap::FLAG) {
        std::process::exit(reap::main(&argv[2..]));
    }
    if argv.get(1).is_some_and(|a| a == turn_limits::FLAG) {
        std::process::exit(turn_limits::main(&argv[2..]));
    }
    if argv.get(1).is_some_and(|a| a == turn_limits::JOB_FLAG) {
        std::process::exit(turn_limits::job_main(&argv[2..]));
    }
    if argv.get(1).is_some_and(|a| a == "--release") {
        // The release this binary was built for (build.rs; "dev" for a source build). `--version` stays the protocol version.
        println!("{}", runner::RUNNER_RELEASE);
        std::process::exit(0);
    }
    if argv.get(1).is_some_and(|a| a == "--build-id") {
        // The source fingerprint build.rs stamped in: runner_support/engine.py rebuilds when the checkout's differs.
        println!("{}", BUILD_ID);
        std::process::exit(0);
    }
    let cli = Cli::parse();
    if let Command::GitCredential { socket, action, .. } = &cli.command {
        if action.as_deref().is_some_and(|a| a != "get") {
            std::process::exit(0);
        }
        std::process::exit(gitcred::git_credential_main(socket.clone()));
    }
    if let Command::Worktree { action } = &cli.command {
        let (operation, value, task) = match action {
            WorktreeAction::Add { repo, task } => ("add", repo, task),
            WorktreeAction::Attach { path, task } => ("attach", path, task),
            WorktreeAction::Setup { repo, task } => ("setup", repo, task),
        };
        std::process::exit(worktrees::cli::main(operation, value, task.as_deref()));
    }
    util::start_clock();
    if let Command::Flight {
        action: FlightAction::Summary {
            since,
            dir: Some(dir),
        },
    } = &cli.command
    {
        std::process::exit(flight_summary(dir, since));
    }
    let path = cli.config.unwrap_or_else(commands::default_config);
    if let Command::Enroll {
        url,
        code_file,
        label,
        projects,
        environment,
    } = &cli.command
    {
        // Before Config::load: enrolling is what writes it.
        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("tokio runtime");
        match rt.block_on(commands::enroll(
            &path,
            url,
            code_file,
            label,
            projects,
            environment,
        )) {
            Ok(out) => println!("{}", util::py_dumps(&out)),
            Err((2, message)) => fail(&message),
            Err((code, message)) => {
                eprintln!("tico-runner: {message}");
                std::process::exit(code);
            }
        }
        std::process::exit(0);
    }
    let mut config = config::Config::load(&path).unwrap_or_else(|e| fail(&e));
    gitlocks::own(&[config.projects_dir(), config.state_dir(), env::root()]);
    gitlocks::own_checkout(&env::root());
    // Before any thread starts, and before `profile login` looks for its harness.
    harness_tools::expose_if_owned(&config);
    if let Command::Profile { action } = cli.command {
        std::process::exit(profile_main(action, &mut config));
    }
    if let Command::Screen { action } = cli.command {
        std::process::exit(screen_main(action, &mut config));
    }
    if let Command::Flight {
        action: FlightAction::Summary { since, .. },
    } = &cli.command
    {
        std::process::exit(flight_summary(&config.state_dir(), since));
    }
    if let Command::Run | Command::Doctor = cli.command {
        // Puts the tools bin on PATH, so it runs before any thread reads the environment. Doctor keeps its own
        // harness state, as Python's did, so a check never rewrites the running runner's.
        match cli.command {
            Command::Doctor => harness_tools::init_at(
                &config,
                path.parent()
                    .unwrap_or(std::path::Path::new("."))
                    .join("harnesses-doctor.json"),
            ),
            _ => harness_tools::init(&config),
        };
    }
    if let Command::Run = cli.command {
        open_files::raise();
    }
    let rt = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(worker_threads(std::thread::available_parallelism().ok()))
        .enable_all()
        .build()
        .expect("tokio runtime");
    std::process::exit(rt.block_on(async move { start(cli.command, config).await }));
}

/// The runtime's async workers: one per CPU, at least four so a few turns' busy moments never queue every other turn's
/// heartbeat and stream behind them on a small computer, and at most eight, as the runner's own work is mostly waiting.
fn worker_threads(cpus: Option<std::num::NonZeroUsize>) -> usize {
    cpus.map_or(4, |n| n.get()).clamp(4, 8)
}

/// A stop signal's stream: tokio's `Signal`, or a test's channel.
trait StopSignal {
    fn next(&mut self) -> impl std::future::Future<Output = ()>;
}

impl StopSignal for tokio::signal::unix::Signal {
    async fn next(&mut self) {
        self.recv().await;
    }
}

/// Until the runner is to stop now. When it drains on stop (runner::drains_on_stop), a first SIGTERM starts the
/// drain (`drain`, Runner::shut_down) and a second SIGTERM or a SIGINT stops at once; a SIGINT always stops at once.
async fn until_stop(
    drains: bool,
    term: &mut impl StopSignal,
    int: &mut impl StopSignal,
    drain: impl FnOnce(),
) {
    if drains {
        tokio::select! {
            _ = term.next() => drain(),
            _ = int.next() => return,
        }
    }
    tokio::select! { _ = term.next() => {}, _ = int.next() => {} }
}

async fn start(command: Command, config: config::Config) -> i32 {
    let client =
        client::Client::new(&config.url(), &config.token(), 10, 1).unwrap_or_else(|e| fail(&e));
    let refused = |(code, message): commands::Refusal| {
        if code == 2 {
            fail(&message);
        }
        eprintln!("tico-runner: {message}");
        code
    };
    match &command {
        Command::Adopt { team, bot } => {
            return match commands::adopt(&config, &client, team.as_deref(), bot).await {
                Ok(lines) => {
                    lines.iter().for_each(|l| println!("{l}"));
                    0
                }
                Err(r) => refused(r),
            };
        }
        Command::Doctor => {
            return match commands::doctor(&config, &client).await {
                Ok((out, ready)) => {
                    println!("{}", serde_json::to_string_pretty(&out).unwrap_or_default());
                    i32::from(!ready)
                }
                Err(r) => refused(r),
            };
        }
        _ => {}
    }
    if let Command::Status = command {
        let read = async {
            Ok::<_, client::ApiError>((
                client.get("runners/assignments").await?,
                client.get("runners/eligible").await?,
            ))
        };
        return match read.await {
            Ok((assignments, eligible)) => {
                let out = serde_json::json!({"runner_id": config.runner_id(), "assignments": assignments, "eligible": eligible});
                println!("{}", serde_json::to_string_pretty(&out).unwrap_or_default());
                0
            }
            Err(e) => {
                eprintln!("tico-runner: {}", runner::describe(&e));
                1
            }
        };
    }
    let state_dir = config.state_dir();
    if let Err(e) = std::fs::create_dir_all(&state_dir) {
        fail(&format!("cannot create {}: {e}", state_dir.display()));
    }
    let _lock = lock::acquire(&state_dir.join("runner.lock")).unwrap_or_else(|e| fail(&e));
    disk_clean::make_room(&config, &state_dir);
    // The mail copy and Google credentials the retired mail job kept on this computer go (docs/mail.md).
    mail_retire::once(&config);
    flight::init(&state_dir);
    panics::install();
    let state = state::State::open(&state_dir).unwrap_or_else(|e| fail(&e));
    // No turn runs yet: a company subscription's sign-in file left from one that was cut off goes.
    model_subscriptions::sweep(&state_dir);
    // Nor is any process kept: the attempt tokens a killed runner's processes read go.
    for tokens in [runner::PI_TOKENS, runner::KEPT_TOKENS] {
        warm::sweep(&state_dir.join(tokens));
    }
    login::sweep_plan_sides(&state_dir);
    login::end_switches(&state_dir);
    // No agy runs yet (runner.lock): the runtime a killed one unpacked goes.
    hosts::antigravity::clear_scratch();
    gateway_relay::sweep(&config.projects_dir());
    follow::record_revision(&state_dir);
    follow::init(&config.data, &state_dir);
    if isolation::enabled() {
        // Sign-ins a person ran as root (`docker exec`) go to the bot user, who runs the harnesses.
        let home = std::path::PathBuf::from(std::env::var("HOME").unwrap_or_default());
        isolation::adopt_store(
            &[".codex", ".claude", ".claude.json", ".gemini", ".config"].map(|p| home.join(p)),
        );
        // Subscription profiles made before their homes were the bot user's, or by `profile add` without isolation.
        for profile in profiles::configured(&config.data) {
            if let Err(e) = profiles::hand_to_bot(&profile) {
                util::log(&format!(
                    "Tico runner: subscription profile {}: {e}",
                    profile.name
                ));
            }
        }
    }
    let mut service = runner::Runner::new(config, client.clone(), state);
    match gitcred::CredentialSocket::serve(client.clone(), service.tokens.clone()) {
        Ok(socket) => service.socket = Some(socket),
        Err(e) => util::log(&format!(
            "Tico runner: credential socket unavailable ({e}); turns use per-turn GitHub tokens"
        )),
    }
    let service = Arc::new(service);
    let stopper = service.clone();
    tokio::spawn(async move {
        use tokio::signal::unix::{signal, SignalKind};
        let mut term = signal(SignalKind::terminate()).expect("SIGTERM handler");
        let mut int = signal(SignalKind::interrupt()).expect("SIGINT handler");
        until_stop(runner::drains_on_stop(), &mut term, &mut int, || {
            stopper.shut_down()
        })
        .await;
        stopper
            .stop
            .store(true, std::sync::atomic::Ordering::SeqCst);
        stopper.events.wake.notify_one();
    });
    util::log(&format!(
        "Tico runner {} (rust) started for {}",
        runner::RUNNER_RELEASE,
        service.config.runner_id()
    ));
    tls::announce(util::log);
    // No launchd here (TICO_SIDE_JOBS=1): the runner also supervises importers and close-calls.
    let side = sidejobs::start(&service.config, service.events.clone());
    screen::start(
        service.config.path.clone(),
        client.clone(),
        service.events.clone(),
    );
    browser_exit::start(client.clone());
    browser::start(service.config.clone());
    let idle = service.run().await;
    browser::shutdown().await;
    screen::shutdown().await;
    if let Some((task, stop)) = side {
        stop.notify_one();
        let _ = task.await;
    }
    if idle {
        0
    } else {
        sandbox::restart_code()
    }
}

#[cfg(test)]
mod build_id_tests {
    /// build.rs's SHA-256 and file list agree with `ring` here and with runner_support/engine.py `source_id`.
    #[test]
    fn the_build_id_is_the_checkouts_source_id() {
        let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .unwrap();
        let mut names = vec![
            "runner-rs/build.rs".to_string(),
            "runner-rs/Cargo.toml".into(),
            "runner-rs/Cargo.lock".into(),
        ];
        let mut stack = vec![root.join("runner-rs/src")];
        while let Some(dir) = stack.pop() {
            for p in std::fs::read_dir(&dir).unwrap().flatten().map(|e| e.path()) {
                if p.is_dir() {
                    stack.push(p);
                } else {
                    names.push(p.strip_prefix(root).unwrap().display().to_string());
                }
            }
        }
        for p in std::fs::read_dir(root.join("runner-rs/harnesses"))
            .unwrap()
            .flatten()
            .map(|e| e.path())
        {
            if p.extension().is_some_and(|e| e == "toml") {
                names.push(p.strip_prefix(root).unwrap().display().to_string());
            }
        }
        names.sort();
        let mut data = vec![];
        for name in names {
            let bytes = std::fs::read(root.join(&name)).unwrap();
            data.extend_from_slice(format!("{name}\0{}\0", bytes.len()).as_bytes());
            data.extend_from_slice(&bytes);
        }
        let digest = ring::digest::digest(&ring::digest::SHA256, &data);
        let id: String = digest.as_ref()[..8]
            .iter()
            .map(|b| format!("{b:02x}"))
            .collect();
        assert_eq!(super::BUILD_ID, id);
        let python = std::process::Command::new("python3")
            .args(["-c", "import sys; from runner_support.engine import source_id; print(source_id(__import__('pathlib').Path(sys.argv[1])))"])
            .arg(root)
            .current_dir(root)
            .output();
        if let Ok(out) = python {
            assert!(
                out.status.success(),
                "{}",
                String::from_utf8_lossy(&out.stderr)
            );
            assert_eq!(String::from_utf8_lossy(&out.stdout).trim(), id);
        }
    }
}

#[cfg(test)]
mod stop_signal_tests {
    use super::{until_stop, StopSignal};
    use std::time::Duration;

    impl StopSignal for tokio::sync::mpsc::UnboundedReceiver<()> {
        async fn next(&mut self) {
            if self.recv().await.is_none() {
                std::future::pending::<()>().await;
            }
        }
    }

    /// A first SIGINT stops a runner that drains on stop at once, and starts no drain; a SIGTERM drains first and the
    /// next signal of either kind stops it.
    #[tokio::test]
    async fn a_first_sigint_stops_a_draining_runner_at_once() {
        for drains in [true, false] {
            let (term_tx, mut term) = tokio::sync::mpsc::unbounded_channel();
            let (int_tx, mut int) = tokio::sync::mpsc::unbounded_channel();
            int_tx.send(()).unwrap();
            let mut drained = false;
            tokio::time::timeout(
                Duration::from_secs(5),
                until_stop(drains, &mut term, &mut int, || drained = true),
            )
            .await
            .unwrap_or_else(|_| panic!("a first SIGINT was swallowed (drains {drains})"));
            assert!(!drained, "a SIGINT starts no drain");
            drop(term_tx);
        }
        let (term_tx, mut term) = tokio::sync::mpsc::unbounded_channel();
        let (int_tx, mut int) = tokio::sync::mpsc::unbounded_channel::<()>();
        term_tx.send(()).unwrap();
        let drained = std::cell::Cell::new(false);
        let stop = until_stop(true, &mut term, &mut int, || drained.set(true));
        tokio::pin!(stop);
        // Polled once: the first SIGTERM starts the drain and the wait goes on.
        tokio::select! {
            biased;
            _ = stop.as_mut() => panic!("one SIGTERM stopped a draining runner at once"),
            _ = std::future::ready(()) => {}
        }
        assert!(drained.get());
        term_tx.send(()).unwrap();
        tokio::time::timeout(Duration::from_secs(5), stop)
            .await
            .expect("a second SIGTERM stops at once");
        drop(int_tx);
    }
}
