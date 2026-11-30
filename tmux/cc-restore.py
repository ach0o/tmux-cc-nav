#!/usr/bin/env python3
"""tmux 창 배치와 Claude 세션을 저장했다가, tmux를 다시 켜면 되살린다.

save:    지금 tmux 서버의 세션 · 창(이름, 배치) · pane(폴더) · pane에서 도는 Claude 세션 id를
         ~/.tmux/cc-restore.json 에 적음.
loop:    tmux 서버마다 하나만 돌며 60초마다 save. 서버가 꺼지면 같이 끝남.
         첫 저장도 60초 뒤: 복원 직후 Claude가 아직 안 뜬 상태를 저장하지 않게.
         파일이 다른 tmux 서버(재시작 전) 것이면 먼저 cc-restore.last.json 으로 옮겨 둠.
restore: 재시작 전 서버의 기록으로 창을 다시 만들고, Claude pane에서 claude --resume <id> 실행.
         한 서버에서 한 번만 (@ccnav_restored). 다 쓴 기록은 cc-restore.done.json 으로 옮김.
"""
import glob, json, os, re, shlex, subprocess, sys, time

D = os.path.expanduser('~/.tmux')
CUR, LAST, DONE = (os.path.join(D, f) for f in ('cc-restore.json', 'cc-restore.last.json', 'cc-restore.done.json'))
F = '\x1f'


def tmux(*a):
    return subprocess.run(['tmux', *a], capture_output=True, text=True)


def load(path):
    try:
        return json.load(open(path))
    except Exception:
        return None


def claude_sessions():
    # pane id -> (window id, Claude 세션 id, 시작 폴더). 살아 있는 세션 파일만
    out = {}
    for f in glob.glob(os.path.expanduser('~/.claude/sessions/*.json')):
        d = load(f) or {}
        m = re.fullmatch(r'(.*):(@\d+)\.(%\d+)', str(d.get('tmux', '')))
        if not m or not d.get('sessionId'):
            continue
        try:
            os.kill(int(d.get('pid')), 0)
        except (OSError, TypeError, ValueError):
            continue
        out[m.group(3)] = (m.group(2), d['sessionId'], d.get('cwd', ''))
    return out


def save():
    pid = tmux('display', '-p', '#{pid}').stdout.strip()
    if not pid:
        return
    old = load(CUR)
    # 재시작 전 서버의 마지막 기록은 덮어쓰지 않고 옮겨 둠 (restore가 이것을 씀)
    if old and old.get('server') != pid and old.get('windows'):
        os.replace(CUR, LAST)
    cl = claude_sessions()
    rows = tmux('list-panes', '-a', '-F', F.join([
        '#{session_name}', '#{window_id}', '#{window_index}', '#{window_name}', '#{automatic-rename}',
        '#{window_layout}', '#{pane_id}', '#{pane_current_path}'])).stdout
    wins = {}
    for line in rows.splitlines():
        sess, wid, idx, name, auto, layout, pane, cwd = line.split(F)
        w = wins.setdefault(wid, {'session': sess, 'index': int(idx), 'name': '' if auto == '1' else name,
                                  'layout': layout, 'panes': []})
        p = {'cwd': cwd}
        c = cl.get(pane)
        if c and c[0] == wid:
            p['claude'], p['cwd'] = c[1], c[2] or cwd
        w['panes'].append(p)
    tmp = CUR + '.tmp'
    json.dump({'server': pid, 'windows': sorted(wins.values(), key=lambda w: (w['session'], w['index']))},
              open(tmp, 'w'), ensure_ascii=False, indent=1)
    os.replace(tmp, CUR)


def loop():
    every = int(os.environ.get('CCNAV_SAVE_EVERY', 60))   # 테스트에서 줄임
    me = str(os.getpid())
    other = tmux('show', '-gv', '@ccnav_saver').stdout.strip()
    if other:   # 이미 도는 저장 프로세스가 있으면 끝냄 (설정을 다시 읽을 때)
        try:
            os.kill(int(other), 0)
            return
        except (OSError, ValueError):
            pass
    tmux('set', '-g', '@ccnav_saver', me)
    while True:
        time.sleep(every)
        r = tmux('show', '-gv', '@ccnav_saver')
        if r.returncode or r.stdout.strip() != me:   # 서버가 꺼졌거나 다른 프로세스로 바뀜
            return
        save()


def restore():
    if tmux('show', '-gv', '@ccnav_restored').stdout.strip():
        return
    tmux('set', '-g', '@ccnav_restored', '1')
    pid = tmux('display', '-p', '#{pid}').stdout.strip()
    snap = load(CUR)
    src = CUR
    if not snap or snap.get('server') == pid:
        snap, src = load(LAST), LAST
    if not snap or not snap.get('windows'):
        return
    nw = nc = 0
    for w in snap['windows']:
        s, panes = w['session'], w['panes']
        name = ['-n', w['name']] if w['name'] else []
        first = ['-c', panes[0]['cwd'], '-P', '-F', '#{window_id}']
        if tmux('has-session', '-t', f'={s}').returncode:
            r = tmux('new-session', '-d', '-s', s, *name, *first)
        else:
            r = tmux('new-window', '-d', '-t', f'={s}:{w["index"]}', *name, *first)
            if r.returncode:   # 같은 번호 창이 이미 있으면 뒤에 붙임
                r = tmux('new-window', '-d', '-t', f'={s}:', *name, *first)
        wid = r.stdout.strip()
        if not wid:
            continue
        nw += 1
        ids = [tmux('display', '-p', '-t', wid, '#{pane_id}').stdout.strip()]
        for p in panes[1:]:
            ids.append(tmux('split-window', '-d', '-t', ids[-1], '-c', p['cwd'], '-P', '-F', '#{pane_id}').stdout.strip())
        tmux('select-layout', '-t', wid, w['layout'])
        for pane, p in zip(ids, panes):
            if p.get('claude'):
                nc += 1
                tmux('send-keys', '-t', pane,
                     f'cd -- {shlex.quote(p["cwd"])} && claude --resume {shlex.quote(p["claude"])}', 'Enter')
    os.replace(src, DONE)
    subprocess.run([os.path.join(D, 'cc-color.sh')], capture_output=True)
    tmux('display-message', f'tmux-cc-nav: 창 {nw}개, Claude {nc}개 복원')


if __name__ == '__main__':
    {'save': save, 'loop': loop, 'restore': restore}.get(sys.argv[1] if len(sys.argv) > 1 else '', lambda: sys.exit('save | loop | restore'))()
