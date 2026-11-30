"""Run install scripts on customer servers over the system OpenSSH client, streaming output lines.

Host keys are trusted on first use per workspace (`accept-new`) and pinned afterwards, so a changed
host key stops the job. Scripts go over stdin to `bash -se`, which avoids shell quoting of commands.
"""
import asyncio
import getpass
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from backend import console_store as store

SSH_BIN = os.environ.get('AICAP_CONSOLE_SSH_BIN', 'ssh')
KEYGEN_BIN = os.environ.get('AICAP_CONSOLE_SSH_KEYGEN', 'ssh-keygen')
ANSI = re.compile(r'\x1b\[[0-9;?]*[A-Za-z]')


def known_hosts(workspace_id):
    folder = Path(store.DB_PATH).parent / 'console-known-hosts'
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f'workspace-{int(workspace_id)}'
    path.touch(exist_ok=True)
    return path


def _private_file(pem):
    handle = tempfile.NamedTemporaryFile('w', delete=False, prefix='qless-key-', suffix='.pem', newline='\n')
    with handle:
        handle.write(pem if pem.endswith('\n') else pem + '\n')
    path = Path(handle.name)
    os.chmod(path, 0o600)
    if sys.platform == 'win32':  # OpenSSH for Windows checks ACLs, not mode bits
        subprocess.run(['icacls', str(path), '/inheritance:r', '/grant:r', f'{getpass.getuser()}:F'],
                       capture_output=True, check=False)
    return path


def host_label(host, port):
    return host if int(port) == 22 else f'[{host}]:{port}'


def host_fingerprint(workspace_id, host, port):
    result = subprocess.run([KEYGEN_BIN, '-l', '-F', host_label(host, port), '-f', str(known_hosts(workspace_id))],
                            capture_output=True, text=True, check=False)
    match = re.search(r'(SHA256:[A-Za-z0-9+/=]+)', result.stdout)
    return match.group(1) if match else None


async def run_script(workspace_id, server, pem, script, on_line, timeout=3600):
    """Run `script` on `server`; calls on_line(stream, text) per output line. Returns the exit code."""
    key = _private_file(pem)
    command = [SSH_BIN, '-T', '-i', str(key), '-p', str(server['ssh_port']),
               '-o', 'BatchMode=yes', '-o', 'IdentitiesOnly=yes', '-o', 'ConnectTimeout=10',
               '-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=4',
               '-o', 'StrictHostKeyChecking=accept-new', '-o', f'UserKnownHostsFile={known_hosts(workspace_id)}',
               '-o', 'LogLevel=ERROR', '--', f"{server['ssh_user']}@{server['host']}", 'bash -s']
    process = await asyncio.create_subprocess_exec(*command, stdin=asyncio.subprocess.PIPE,
                                                   stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)

    async def pump(stream, name):
        buffer = b''
        while True:
            chunk = await stream.read(4096)
            if not chunk:
                break
            buffer += chunk
            # Progress bars rewrite the line with \r; treat it as a line break so updates stream.
            *lines, buffer = re.split(rb'\r\n|\n|\r', buffer)
            for raw in lines:
                text = ANSI.sub('', raw.decode('utf-8', 'replace')).rstrip()
                if text:
                    on_line(name, text[:2000])
        if buffer.strip():
            on_line(name, ANSI.sub('', buffer.decode('utf-8', 'replace')).rstrip()[:2000])

    try:
        process.stdin.write(('set -o pipefail\n' + script + '\n').encode('utf-8'))
        await process.stdin.drain()
        process.stdin.close()
        await asyncio.wait_for(asyncio.gather(pump(process.stdout, 'stdout'), pump(process.stderr, 'stderr'),
                                              process.wait()), timeout)
        return process.returncode
    except asyncio.TimeoutError:
        process.kill()
        on_line('stderr', f'시간 초과({timeout}초)로 중단했습니다.')
        return 124
    except asyncio.CancelledError:
        process.kill()
        raise
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        try:
            key.unlink()
        except OSError:
            pass
