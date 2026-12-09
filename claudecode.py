"""Ask Claude through the Claude Code command line, so a Claude Pro/Max subscription pays instead of API credits.

Runs `claude -p` with every tool turned off, no saved session, and the game's own system prompt, from an empty
folder (so no project CLAUDE.md is picked up). The prompt goes in on stdin. It needs Claude Code installed and
signed in once: open a terminal, run `claude`, then /login.
"""
import json
import os
import re
import shutil
import subprocess

import paths

WORK = os.path.join(paths.DATA, 'claude-code')
LOGIN_HELP = ('Claude Code is signed out (its sign-in expired or was never done). In Lab mode press "Sign in" at the '
              'top of the chat, or run  claude auth login  in a terminal, and finish signing in in your browser. '
              'Then ask again.')
# what Claude Code says when it has no working sign-in (expired or missing OAuth, a refused token, no account);
# whole words only, so a stack trace or a file name never reads as "signed out"
_LOGIN_ERROR = re.compile(r'not logged in|\blog ?in\b|/login|failed to authenticate|authentication[ _](error|failed|required)|'
                          r'\boauth\b|\bunauthori[sz]ed\b|invalid api key|invalid bearer|no credentials|invalid credentials|'
                          r'api error:? 401\b|status(code)?:? 401\b|token (has )?expired|session expired', re.I)


def is_login_error(text):
    return bool(_LOGIN_ERROR.search(str(text or '')))


def login_error(detail):
    """LOGIN_HELP with Claude Code's own words after it (callers test err.startswith(LOGIN_HELP))."""
    detail = ' '.join(str(detail or '').split())[:160]
    return LOGIN_HELP + (' [Claude Code: %s]' % detail if detail else '')


def path():
    found = shutil.which('claude')
    if found:
        return found
    home = os.path.expanduser('~')
    cands = [os.path.join(home, '.local', 'bin', 'claude.exe'), os.path.join(home, '.local', 'bin', 'claude'),
             os.path.join(home, '.claude', 'local', 'claude'), os.path.join(home, '.claude', 'local', 'bin', 'claude'),
             os.path.join(os.environ.get('APPDATA', ''), 'npm', 'claude.cmd'),
             '/opt/homebrew/bin/claude', '/usr/local/bin/claude', '/usr/bin/claude', os.path.join(home, '.npm-global', 'bin', 'claude')]
    for cand in cands:
        if cand and os.path.isfile(cand):
            return cand
    return None


def installed():
    return path() is not None


def _clean_env():
    """The game's environment without a parent Claude Code session's settings (the game is often started from one)."""
    env = dict(os.environ)
    if env.get('CLAUDECODE'):
        for k in list(env):
            if k == 'CLAUDECODE' or k.startswith('CLAUDE_CODE_') or k == 'ANTHROPIC_BASE_URL':
                env.pop(k)
    return env


def auth_state(timeout=20):
    """(signed in, stamp) from `claude auth status`: a local check, no request is sent and nothing counts toward the
    plan. signed in is True / False, or None when Claude Code is missing or too old to say. A stored sign-in whose
    token the server already refused still reads True here, so callers only trust a change: stamp is the time the
    stored sign-in was last written (None where it is not kept in a file, e.g. the macOS keychain)."""
    exe = path()
    if not exe:
        return None, None
    try:
        run = subprocess.run([exe, 'auth', 'status', '--json'], capture_output=True, timeout=timeout,
                             cwd=os.path.expanduser('~'), env=_clean_env(),
                             creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        out = run.stdout.decode('utf-8', 'replace')
        data = json.loads(out[out.find('{'):out.rfind('}') + 1]) if '{' in out else {}
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None, None
    if 'loggedIn' not in data:
        return None, None
    creds = os.path.join(data.get('configDirectory') or os.path.join(os.path.expanduser('~'), '.claude'), '.credentials.json')
    try:
        stamp = os.path.getmtime(creds)
    except OSError:
        stamp = None
    return bool(data['loggedIn']), stamp


def signed_in(timeout=20):
    """True / False / None from auth_state() (see its caveat about refused tokens)."""
    return auth_state(timeout)[0]


def open_login_window():
    """Open Claude Code's sign-in (`claude auth login`, which goes on in the browser) in a new terminal window that
    stays open. Returns (ok, message)."""
    import sys
    exe = path()
    if not exe:
        return False, 'Claude Code is not installed (https://claude.com/claude-code).'
    home = os.path.expanduser('~')
    cmd = [exe, 'auth', 'login']         # versions without it say so in the window: then run claude and type /login
    try:
        env = _clean_env()
        if os.name == 'nt':
            # through the console shell, so the window stays open (and shows any error) when the sign-in ends
            subprocess.Popen([os.environ.get('COMSPEC', 'cmd.exe'), '/k'] + cmd, cwd=home, env=env,
                             creationflags=getattr(subprocess, 'CREATE_NEW_CONSOLE', 0x10))
        elif sys.platform == 'darwin':
            script = ' '.join("'%s'" % c.replace("'", "'\\''") for c in cmd)
            script = script.replace('\\', '\\\\').replace('"', '\\"')          # into an AppleScript string
            subprocess.Popen(['osascript', '-e', 'tell application "Terminal" to do script "%s"' % script], env=env)
        else:
            for term in (['x-terminal-emulator', '-e'], ['gnome-terminal', '--'], ['konsole', '-e'], ['xterm', '-e']):
                if shutil.which(term[0]):
                    subprocess.Popen(term + cmd, cwd=home, env=env)
                    break
            else:
                return False, 'No terminal found: open one and run: claude auth login'
    except OSError as e:
        return False, 'Could not open Claude Code: %s' % e
    return True, 'Claude sign-in opened: finish it in your browser (and the window). The Lab notices when you are signed in.'


def ask(model, system, prompt, name='assistant', effort='medium', timeout=300):
    """Returns (text, error). error is a sentence meant for the player."""
    exe = path()
    if not exe:
        return None, 'Claude Code is not installed (https://claude.com/claude-code).'
    os.makedirs(WORK, exist_ok=True)
    sys_file = os.path.join(WORK, '%s-system.txt' % name)
    with open(sys_file, 'w', encoding='utf-8') as f:
        f.write(system)
    env = _clean_env()
    cmd = [exe, '-p', '--model', model, '--system-prompt-file', sys_file, '--tools', '', '--output-format', 'json',
           '--no-session-persistence', '--strict-mcp-config', '--disable-slash-commands', '--effort', effort]
    try:
        run = subprocess.run(cmd, input=prompt.encode('utf-8'), capture_output=True, timeout=timeout, cwd=WORK, env=env,
                             creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except subprocess.TimeoutExpired:
        return None, 'Claude Code took longer than %d s.' % timeout
    except OSError as e:
        return None, 'Could not start Claude Code: %s' % e
    out = run.stdout.decode('utf-8', 'replace').strip()
    try:
        data = json.loads(out[out.find('{'):]) if '{' in out else {}
    except ValueError:
        data = {}
    result = str(data.get('result') or '')
    if not data:
        err = (run.stderr.decode('utf-8', 'replace') or out).strip()
        if is_login_error(err):
            return None, login_error(err)
        return None, 'Claude Code failed: %s' % (err[:200] or 'no output')
    if data.get('is_error'):
        low = result.lower()
        if is_login_error(result):
            return None, login_error(result)
        if 'limit' in low:
            return None, 'Claude Code: %s' % result[:200]
        return None, 'Claude Code: %s' % (result[:200] or 'request failed')
    return (result.strip() or None), (None if result.strip() else 'Claude Code returned no text.')


def transcript(messages):
    """Flatten a user/assistant message list into one prompt (Claude Code -p takes a single message)."""
    if len(messages) == 1:
        return messages[0]['content']
    parts = ['Conversation so far (the last PLAYER message is the one to answer):']
    for m in messages:
        parts.append('%s:\n%s' % ('PLAYER' if m['role'] == 'user' else 'YOU', m['content']))
    return '\n\n'.join(parts)
