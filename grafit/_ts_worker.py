"""Один временный процесс Compiler API для разных запусков refresh и watch."""
from __future__ import annotations

import json
import os
import socket
import stat
import subprocess
import threading

from . import _compiler_cache


def _connect(client, directory, name, command):
    import fcntl

    # На старте несколько параллельных load не должны запустить по копии Node.
    # Путь через fd также работает при длинном GRAFIT_HOME на Linux.
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        address = str(directory / name)
        if len(os.fsencode(address)) >= 100:
            address = f'/proc/self/fd/{fd}/{name}'
        try:
            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISSOCK(st.st_mode) or st.st_uid != os.getuid():
                raise PermissionError('Недоверенный канал компилятора')
            try:
                client.connect(address)
                return
            except ConnectionRefusedError:
                os.unlink(name, dir_fd=fd)  # остался после завершения процесса
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(address)
            listener.listen(8)
            handle = listener.fileno()
            proc = subprocess.Popen([*command, str(handle)], cwd='/', env={}, pass_fds=(handle,),
                                    start_new_session=True, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            threading.Thread(target=proc.wait, daemon=True).start()
            client.connect(address)
    finally:
        os.close(fd)


def analyze(root, node, script, library, payload):
    command = [node, '--max-old-space-size=1536', script, library]
    body = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode()
    directory = _compiler_cache.directory(root)
    if directory and hasattr(socket, 'AF_UNIX'):
        name = 'ts-' + _compiler_cache.toolchain(node, script, library)[:32] + '.sock'
        try:
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(90)
                _connect(client, directory, name, command)
                client.sendall(body)
                client.shutdown(socket.SHUT_WR)
                with client.makefile('rb') as response:
                    return json.load(response)
        except TimeoutError:
            raise
        except (OSError, ValueError):
            pass  # недоступен IPC, истёк срок жизни или оборвался ответ — холодный запуск
    proc = subprocess.run(command, input=body, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          cwd='/', env={}, timeout=90, check=True)
    return json.loads(proc.stdout)
