//! Prefixes for top-level temp files and folders that the runner manages itself.

macro_rules! prefixes {
    ($($name:ident = $prefix:literal),+ $(,)?) => {
        $(pub const $name: &str = $prefix;)+

        pub const PROTECTED: &[&str] = &[
            $($name,)+
            // Legacy helpers: runner_support/safe_git.py and runner_support/cloud_machine.py.
            "tico-git-trust-",
            "tico-sudoers.",
        ];
    };
}

prefixes! {
    AGY = "tico-agy-",
    BROWSER_PROBE = "tico-browser-probe-",
    CLAUDE_MODELS = "tico-claude-models-",
    CLAUDE_REAP = "tico-claude-reap-",
    CONFIG_READ = "tico-config-read-",
    CREDENTIALS = "tico-credentials-",
    EMPTY_HOOKS = "tico-empty-hooks-",
    MAKE_PAGE = "tico-make-page-",
    MERGE_ATTRIBUTES = "tico-merge-attributes-",
    PERSONAL = "tico-personal-",
    PLAN_MODELS = "tico-plan-models-",
    PLAN_USAGE = "tico-plan-usage-",
    SCREEN = "tico-screen-",
    TRUST = "tico-trust-",
    TURN_CHROME = "tico-turn-chrome-",
    TURN_SCREEN = "tico-turn-screen-",
}
