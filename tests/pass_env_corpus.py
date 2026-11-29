"""One sample corpus of ``jobs.pass_env`` names, run through both the gateway and the config."""

from __future__ import annotations

# Refused: loader, interpreter, shell-startup and git exec/config names (any case), plus the
# names the launch environment already carries.
REFUSED: list[str] = [
    "GIT_CONFIG", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "git_config_global",
    "Git_Config_Count", "LD_", "LD_PRELOAD", "LD_LIBRARY_PATH", "ld_preload", "Ld_Audit",
    "DYLD_", "DYLD_INSERT_LIBRARIES", "DYLD_FALLBACK_LIBRARY_PATH", "dyld_insert_libraries",
    "PYTHON", "PYTHONPATH", "PYTHONSTARTUP", "PYTHONHOME", "pythonpath", "PYTHONXYZ",
    "BASH_FUNC_", "BASH_FUNC_x", "bash_func_x", "MALLOC_", "MALLOC_CONF", "malloc_perturb_",
    "BASH_ENV", "ENV", "IFS", "SHELLOPTS", "PS4", "PROMPT_COMMAND", "NODE_OPTIONS", "PERL5OPT",
    "PERL5LIB", "RUBYOPT", "RUBYLIB", "JAVA_TOOL_OPTIONS", "GIT_SSH", "GIT_SSH_COMMAND",
    "GIT_EXEC_PATH", "GIT_PROXY_COMMAND", "GIT_DIR", "GIT_WORK_TREE", "GCONV_PATH", "NLSPATH",
    "LOCPATH", "bash_env", "Env", "ifs", "node_options", "git_ssh_command", "git_dir",
    "HOME", "PATH", "LANG", "LC_ALL", "TZ", "XDG_CONFIG_HOME", "XDG_STATE_HOME",
    "XDG_RUNTIME_DIR", "path", "Home", "xdg_runtime_dir",
    "NODE_PATH", "GLIBC_TUNABLES", "PERL5DB", "PERLLIB", "RUBYGEMS_GEMDEPS", "CLASSPATH",
    "JDK_JAVA_OPTIONS", "_JAVA_OPTIONS", "BASH_XTRACEFD", "GIT_EXTERNAL_DIFF", "GIT_PAGER",
    "GIT_EDITOR", "GIT_SEQUENCE_EDITOR", "GIT_TEMPLATE_DIR", "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR",
    "SSLKEYLOGFILE", "OPENSSL_", "OPENSSL_CONF", "DOTNET_STARTUP_HOOKS", "GIT_TRACE",
    "GIT_TRACE_X", "node_path", "openssl_conf", "git_pager",
]  # fmt: skip

# Valid names that must stay allowed (near misses of the refused ones included).
ALLOWED: list[str] = [
    "GIT_ASKPASS", "SSH_ASKPASS", "GH_TOKEN", "GITLAB_TOKEN", "MY_VAR", "_x", "A", "A1_b",
    "GITCONFIG", "GIT_CONFI", "GIT_CONF", "XGIT_CONFIG", "LD", "LDX", "XLD_PRELOAD", "DYLD",
    "PYTHO", "PY_THON", "XPYTHON", "BASH_FUNC", "BASH_FUN_x", "MALLOC", "MALLO_C", "BASH_ENVX",
    "ENVIRON", "ENV2", "XENV", "IFS2", "PS1", "PS40", "SHELLOPT", "GIT_SSH2", "GIT_DIRX",
    "GIT_WORK", "NODE_PATHS", "CLASSPATHS", "GIT_PAGERS", "DOTNET", "OPENSSL", "SSLKEYLOGFILEX",
    "GIT_TRAC", "LC_ALL2", "LC_CTYPE", "HOME2", "PATHX", "TZ_X", "a" * 128,
]  # fmt: skip

# Not valid names at all (both sides reject: format, not the blocklist).
MALFORMED: list[str] = [
    "", " ", "1BAD", "9", "A=B", "A=", "=", "A\x00", "\x00", "A\n", "\nA", "A B", "A-B", "A.B",
    "Aé", "À", "Ａ", "A\r", "A\t", "$A", "A;", "a" * 129, "a" * 100_000,
]  # fmt: skip

CORPUS: list[str] = REFUSED + ALLOWED + MALFORMED
