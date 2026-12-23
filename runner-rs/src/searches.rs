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

/// Whether a turn or a job this runner started is running it. The runner's own searches are its own business; a job
/// leads a session of its own (hosts::new_group) and can be the search itself.
fn by_a_turn(p: &Proc, procs: &HashMap<u32, Proc>) -> bool {
    let me = std::process::id();
    if p.ppid == me {
        return p.sid == Some(p.id.pid);
    }
    let mut parent = p.ppid;
    for _ in 0..64 {
        match procs.get(&parent) {
            Some(next) if next.ppid == me => return true,
            Some(next) => parent = next.ppid,
            None => return false,
        }
    }
    false
}

fn words(pid: u32) -> Vec<String> {
    let line = std::fs::read(format!("/proc/{pid}/cmdline")).unwrap_or_default();
    // Every word ends in a NUL, the last one too.
    line.strip_suffix(&[0])
        .unwrap_or(&line)
        .split(|b| *b == 0)
        .map(|w| String::from_utf8_lossy(w).into_owned())
        .collect()
}

/// Whether this command searches a folder that holds every agent's work: the workspace or one above it. Claude Code
/// runs `find` as `bfs` and `grep` as `ugrep`. Where a word could be a pattern or an option's value, it is taken for
/// one: a missed search costs less than a turn's own one ended.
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
    // The last plain word is where these look, when a pattern comes before it.
    let last = |named: usize| {
        let mut plain = args.iter().filter(|a| !a.starts_with('-'));
        let last = plain.next_back();
        plain.count() >= named && last.is_some_and(everything)
    };
    match program.rsplit('/').next().unwrap_or_default() {
        "find" | "bfs" => {
            // The folders come before the first test (`-name`, `-type`, `(`); only options stand before them.
            let mut before = args.iter();
            let mut found = false;
            while let Some(arg) = before.next() {
                match arg.as_str() {
                    "-S" | "-D" | "-regextype" => {
                        before.next();
                    }
                    "-H" | "-L" | "-P" | "-E" | "-X" | "-x" => {}
                    a if a.starts_with("-O") || a.starts_with("-j") => {}
                    a if a.starts_with(['-', '(', '!']) => break,
                    _ => found |= everything(arg),
                }
            }
            let shallow = args
                .windows(2)
                .any(|two| two[0] == "-maxdepth" && two[1].parse().is_ok_and(|n: u32| n <= 2));
            found && !shallow
        }
        "grep" | "ugrep" => {
            flag(&['r', 'R'], &["--recursive", "--dereference-recursive"]) && last(1)
        }
        "rg" => last(usize::from(!flag(&[], &["--files"]))),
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
            "find / -maxdepth 8 -name AGENTS.md",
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
            "find . -name *.py -exec grep -l /home/runner/workspace {} +",
            "find /home/runner/workspace -maxdepth 1 -name bot-*",
            "rg -g *.rs /home/runner/workspace src",
            "grep -rn -m 1 /home/runner .",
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
        use std::process::{Command, Stdio};
        // Both are shells named `find` that wait on their input and start nothing: one started by a shell, as a turn's
        // is, and one by this process. The script each runs stands where the folder would, above the workspace.
        let script = std::env::temp_dir().join(format!("search-{}", uuid::Uuid::new_v4()));
        std::fs::write(&script, "read x\n").unwrap();
        let workspace = script.join("workspace");
        let mut turn = Command::new("bash")
            .args(["-c", "bash -c 'exec -a find sh \"$0\"' \"$0\"; :"])
            .arg(&script)
            .stdin(Stdio::piped())
            .spawn()
            .unwrap();
        let _open = turn.stdin.take(); // waiting for it would close this, which ends it too
        let mut own = Command::new("sh")
            .arg0("find")
            .arg(&script)
            .stdin(Stdio::piped())
            .spawn()
            .unwrap();
        let by = std::time::Instant::now() + Duration::from_secs(20);
        let first = loop {
            let found = pass(&workspace, &HashSet::new());
            if !found.is_empty() {
                break found;
            }
            assert!(std::time::Instant::now() < by, "the search was not found");
            std::thread::yield_now();
        };
        assert_eq!(first.len(), 1);
        assert!(turn.try_wait().unwrap().is_none(), "one look ends nothing");
        pass(&workspace, &first);
        turn.wait().unwrap(); // the shell goes on once its search has ended
        assert!(own.try_wait().unwrap().is_none());
        own.kill().unwrap();
        own.wait().unwrap();
        std::fs::remove_file(&script).unwrap();
    }
}
