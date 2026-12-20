# -*- coding: utf-8 -*-
"""무거운 일(알람 점검 · 넘김 파일 만들기)을 한 컨테이너 안에서 한 번에 하나만 돌린다.

2026-12-21 04:34 — 새 PC 업로드 사본이 올라오자 알람의 '바로 점검'과 넘김 만들기(자식 프로세스)가 같은 때 사본을 읽었고,
3분 뒤 컨테이너가 통째로 다시 켜졌다(1GiB 안에서 둘이 함께 넘친 것으로 본다). 같은 잠금 파일에 flock 을 걸어 차례로 돌린다.
- 프로세스가 죽으면 운영체제가 잠금을 풀어 준다(남는 표지가 없다).
- 기다리는 동안 tick() 을 불러 알람 심장박동이 끊기지 않게 한다(/api/health 가 10분 넘은 박동을 503 으로 본다).
- wait_sec 을 넘기면 잠금 없이 그대로 돈다(다른 쪽이 멈췄을 수 있다 — 영영 못 도는 것보다 낫다). 잡았는지는 돌려준다.
- fcntl 이 없는 곳(윈도 개발 PC)에서는 아무것도 하지 않는다.
"""
from __future__ import annotations

import contextlib
import errno
import os
import time

WAIT_SEC = 30 * 60


def lock_path() -> str:
    return os.path.join(os.environ.get("TMPDIR", "/tmp"), "oot_heavy.lock")


@contextlib.contextmanager
def heavy(wait_sec: float = WAIT_SEC, tick=None, poll_sec: float = 5.0, sleep_fn=time.sleep, clock=time.time):
    try:
        import fcntl
    except ImportError:                      # 윈도
        yield None
        return
    try:
        f = open(lock_path(), "a+")
    except OSError:                          # 임시 폴더를 못 씀 — 잠금 없이
        yield None
        return
    got, t0 = False, clock()
    try:
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                got = True
                break
            except OSError as e:
                if e.errno not in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK, None):
                    break                    # 이 파일 시스템은 잠금을 못 씀 — 기다리지 않고 잠금 없이
                if clock() - t0 >= wait_sec:
                    break
                if tick:
                    try:
                        tick()
                    except Exception:
                        pass
                sleep_fn(poll_sec)
        yield got
    finally:
        if got:
            try:
                fcntl.flock(f, fcntl.LOCK_UN)
            except OSError:
                pass
        f.close()
