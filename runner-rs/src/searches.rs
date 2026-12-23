//! A search over the whole computer, ended while the disk is what everyone waits for.
//!
//! Every agent here shares one disk, and a `find /` reads as much of it as all their turns together, for minutes. The
//! standing instructions say to search only named folders (instructions.rs); this ends the search that does it anyway.
//! Only what a turn or a job started is looked at, never a person's own command.

use std::collections::{HashMap, HashSet};
use std::path::Path;
use std::sync::Arc;
use std::time::Duration;

use crate::turn_sweep::{command_of, scrub_command, signal, table, Proc, Process};
use crate::util::log;

/// A search seen on two looks in a row is ended.
const EVERY: Duration = Duration::from_secs(20);
/// How much of the last five minutes the computer's work waited for its disk (perf::io_psi, percent) before one is.
const BUSY: f64 = 20.0;

pub async fn run_loop(runner: Arc<crate::runner::Runner>) {
    let workspace = runner.config.projects_dir();
    let mut seen = HashSet::new();
    while !runner.stopping() {
        tokio::time::sleep(EVERY).await;
        if crate::perf::io_psi().is_none_or(|waited| waited < BUSY) {
            seen.clear();
            continue;
        }
        let (workspace, before) = (workspace.clone(), std::mem::take(&mut seen));
        seen = tokio::task::spawn_blocking(move || pass(&workspace, &before))
            .await
            .unwrap_or_default();
    }
}

/// Ends the searches that were there `before` too, and answers with those that are there now.
fn pass(workspace: &Path, before: &HashSet<Process>) -> HashSet<Process> {
    let procs = table();
    let found: HashSet<Process> = procs
        .values()
        .filter(|p| {
            !p.zombie && by_a_turn(p, &procs) && over_everything(&words(p.id.pid), workspace)
        })
        .map(|p| p.id)
        .collect();
    for &search in found.intersection(before) {
        let command = scrub_command(&command_of(search.pid), None);
        if signal(search, libc::SIGTERM) {
            let command: String = command.chars().take(200).collect();
            log(&format!(
                "Tico runner: ended a search over the whole computer while its disk was busy: {command}"
            ));
        }
    }
    found
}

/// Whether something this runner started started it. The runner's own searches are its own business.
fn by_a_turn(p: &Proc, procs: &HashMap<u32, Proc>) -> bool {
    let me = std::process::id();
    let mut parent = p.ppid;
    for _ in 0..64 {
        match procs.get(&parent) {
            Some(next) if next.ppid == me => return true,
            Some(next) if parent != me => parent = next.ppid,
            _ => return false,
        }
    }
    false
}

fn words(pid: u32) -> Vec<String> {
    std::fs::read(format!("/proc/{pid}/cmdline"))
        .unwrap_or_default()
        .split(|b| *b == 0)
        .map(|w| String::from_utf8_lossy(w).into_owned())
        .collect()
}

/// Whether this command searches a folder that holds every agent's work: the workspace or one above it. Claude Code
/// runs `find` as `bfs` and `grep` as `ugrep`.
fn over_everything(words: &[String], workspace: &Path) -> bool {
    let Some((program, args)) = words.split_first() else {
        return false;
    };
    let everything = |arg: &String| arg.starts_with('/') && workspace.starts_with(arg);
    let flag = |short: &[char], long: &[&str]| {
        args.iter().any(|a| {
            long.contains(&a.as_str())
                || (a.starts_with('-') && !a.starts_with("--") && a.contains(short))
        })
    };
    let plain = || args.iter().filter(|a| !a.starts_with('-'));
    match program.rsplit('/').next().unwrap_or_default() {
        "find" | "bfs" => args.iter().enumerate().any(|(at, arg)| {
            // The word after a test such as `-path` is what it compares with, not where it looks.
            let tested = at > 0 && args[at - 1].starts_with('-') && args[at - 1].len() > 2;
            everything(arg) && !tested
        }),
        "grep" | "ugrep" => {
            flag(&['r', 'R'], &["--recursive", "--dereference-recursive"])
                && plain().skip(1).any(everything)
        }
        "rg" => {
            let named = usize::from(!flag(&[], &["--files"]));
            plain().skip(named).any(everything)
        }
        _ => false,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_a_search_over_every_agents_folders_counts() {
        let over = |line: &str| {
            let words: Vec<String> = line.split(' ').map(String::from).collect();
            over_everything(&words, Path::new("/home/runner/workspace"))
        };
        for line in [
            "find / -name new.txt",
            "/usr/bin/find /home/runner -name *review*",
            "bfs -S dfs -regextype findutils-default / -type f -path *lib/values.rb",
            "find -L /home/runner/workspace/ -name AGENTS.md",
            "grep -rn total /home",
            "ugrep --recursive total /",
            "rg -l total /home/runner",
            "rg --files /",
        ] {
            assert!(over(line), "{line}");
        }
        for line in [
            "find . -name new.txt",
            "find /home/runner/workspace/bot-ops -name new.txt",
            "find /usr/lib/ruby -path / -name x",
            "find . -not -path /home/runner -name x",
            "grep -n / notes.txt",
            "grep total /",
            "rg / src",
            "ls /",
            "",
        ] {
            assert!(!over(line), "{line}");
        }
    }

    #[test]
    fn a_turns_search_is_ended_on_the_second_look_and_the_runners_own_is_left() {
        use std::os::unix::process::CommandExt;
        // Both are shells named `find` that wait: one started by a shell, as a turn's is, and one by this process.
        let mut turn = std::process::Command::new("bash")
            .args(["-c", "bash -c 'exec -a find sh -c \"sleep 60; :\" /'; :"])
            .process_group(0)
            .spawn()
            .unwrap();
        let mut own = std::process::Command::new("sh")
            .arg0("find")
            .args(["-c", "sleep 60; :", "/"])
            .process_group(0)
            .spawn()
            .unwrap();
        let workspace = Path::new("/home/runner/workspace");
        let by = std::time::Instant::now() + Duration::from_secs(20);
        let first = loop {
            let found = pass(workspace, &HashSet::new());
            if !found.is_empty() {
                break found;
            }
            assert!(std::time::Instant::now() < by, "the search was not found");
            std::thread::yield_now();
        };
        assert_eq!(first.len(), 1);
        assert!(turn.try_wait().unwrap().is_none(), "one look ends nothing");
        pass(workspace, &first);
        turn.wait().unwrap(); // the shell goes on once its search has ended
        assert!(own.try_wait().unwrap().is_none());
        for group in [turn.id(), own.id()] {
            unsafe { libc::killpg(group as i32, libc::SIGKILL) };
        }
        own.wait().unwrap();
    }
}
