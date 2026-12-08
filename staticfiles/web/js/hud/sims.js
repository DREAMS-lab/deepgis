// Lab simulation desktops on the Earth search page and the moon viewer. The list comes from
// /label/api/sims/?body=<the HUD's body> (any signed-in account). Each Open link is a path on this site.
// A stopped desktop (status down) has no Open link; staff also see unlisted ports and, on lab
// rows carrying control, the simulator's state with Start / Stop / Reset (/ Recover) buttons that
// queue a job on the twin control service and follow it until it finishes.
(function () {
    const list = document.getElementById('simsList');
    const btn = document.getElementById('hudSimsBtn');
    if (!list || !btn) return;

    const cfg = document.getElementById('hudConfig');
    const BODY = cfg && cfg.dataset.body === 'moon' ? 'moon' : 'earth';
    const PANEL_PATH = /^\/openuav\/llm\/40\d{3}\/$/;
    const SESSION_SLUG = /^ktwin-[a-z0-9-]{1,34}$/;
    const LAB_SLUG = /^[a-z0-9][a-z0-9-]{0,39}$/;
    const LAB_ACTIONS = ['start', 'stop', 'reset', 'recover'];
    const ACT_LABEL = { start: 'Start', stop: 'Stop', reset: 'Reset', recover: 'Recover', purge: 'Purge' };
    const ACT_BUSY = { start: 'Starting…', stop: 'Stopping…', reset: 'Resetting…', recover: 'Recovering…', purge: 'Removing…' };
    const SIM_WORDS = {
        running: 'simulator running', held: 'simulator stopped (held)', frozen: 'simulator frozen',
        partial: 'simulator partly up', stopped: 'simulator stopped', 'container stopped': 'container stopped',
    };
    const DOWN_STATES = ['held', 'stopped', 'container stopped', 'unknown'];
    const JOB_POLL_MS = 3000;
    const JOB_GIVE_UP_MS = 8 * 60 * 1000;

    function csrfToken() {
        const el = document.querySelector('input[name=csrfmiddlewaretoken]');
        if (el && el.value) return el.value;
        const hit = document.cookie.split('; ').find(function (c) { return c.indexOf('csrftoken=') === 0; });
        return hit ? decodeURIComponent(hit.split('=').slice(1).join('=')) : '';
    }

    function note(text, href, label) {
        list.replaceChildren();
        const p = document.createElement('p');
        p.className = 'sims-note';
        p.textContent = text;
        list.append(p);
        if (href && label) {
            const a = document.createElement('a');
            a.className = 'sim-open';
            a.href = href;
            a.textContent = label;
            list.append(a);
        }
    }

    function render(sims) {
        list.replaceChildren();
        if (!sims.length) {
            note('No simulations are registered.');
            return;
        }
        sims.forEach(function (sim) {
            if (!sim || typeof sim.url !== 'string' || !PANEL_PATH.test(sim.url)) return;
            const row = document.createElement('div');
            row.className = 'sim-row';
            const text = document.createElement('div');
            text.className = 'sim-row-text';
            const title = document.createElement('div');
            title.className = 'sim-row-name';
            title.textContent = sim.world || sim.name || sim.slug || 'Simulation';
            const robots = document.createElement('div');
            robots.className = 'sim-row-robots';
            const names = Array.isArray(sim.robots) ? sim.robots.filter(function (r) { return typeof r === 'string'; }) : [];
            const yours = sim.kind === 'session';
            const unlisted = sim.kind === 'unlisted';
            const stopped = sim.status === 'down';
            const parts = [names.join(', ')];
            if (yours) parts.push('yours');
            if (unlisted) parts.push('not in the registry');
            if (stopped) parts.push('stopped');
            const control = sim.kind === 'lab' && LAB_SLUG.test(sim.slug || '') && sim.control && typeof sim.control === 'object'
                ? sim.control : null;
            const job = control && control.job && control.job.state === 'running' ? control.job : null;
            if (control && SIM_WORDS[control.sim] && !stopped) parts.push(SIM_WORDS[control.sim]);
            if (job && ACT_BUSY[job.action]) parts.push(ACT_BUSY[job.action].toLowerCase());
            robots.textContent = parts.filter(Boolean).join(' · ');
            if (control && control.detail) robots.title = control.detail;
            text.append(title, robots);
            const actions = document.createElement('div');
            actions.className = 'sim-actions';
            if (!stopped) {
                const link = document.createElement('a');
                link.className = 'sim-open';
                link.href = sim.url;
                link.target = '_blank';
                link.rel = 'noopener noreferrer';
                link.textContent = 'Open';
                actions.append(link);
            }
            if (yours && SESSION_SLUG.test(sim.slug || '')) {
                if (stopped) actions.append(actButton('start', sim.slug));
                else actions.append(actButton('stop', sim.slug));
                actions.append(actButton('purge', sim.slug));
            }
            if (control) {
                const allowed = Array.isArray(control.actions)
                    ? control.actions.filter(function (a) { return LAB_ACTIONS.indexOf(a) >= 0; }) : [];
                const down = DOWN_STATES.indexOf(control.sim) >= 0;
                const shown = allowed.filter(function (a) {
                    if (a === 'start') return down;
                    if (a === 'stop' || a === 'reset') return !down;
                    return true;
                });
                shown.forEach(function (a) {
                    const button = actButton(a, sim.slug, sim.world || sim.slug);
                    if (job) {
                        button.disabled = true;
                        if (a === job.action) button.textContent = ACT_BUSY[a];
                    }
                    actions.append(button);
                });
                if (job) followJob(sim.slug, job.id);
            }
            row.append(text, actions);
            list.append(row);
        });
        if (!list.childElementCount) note('No simulations are registered.');
    }

    function actButton(action, slug, world) {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'sim-act' + (action === 'purge' || action === 'recover' ? ' sim-act-purge' : '');
        button.textContent = ACT_LABEL[action];
        button.addEventListener('click', function () { runAction(button, slug, action, world); });
        return button;
    }

    function confirmText(action, world) {
        if (world === undefined) {
            return action === 'purge' ? 'Remove this digital twin, its container, and its desktop?' : '';
        }
        if (action === 'stop') return 'Stop the simulator on ' + world + '? The desktop stays up and the simulator stays down until started.';
        if (action === 'reset') return 'Reset ' + world + '? The simulator restarts and the vehicles go back to their spawn points.';
        if (action === 'recover') return 'Recover ' + world + '? This restarts its container and sidecars, then the simulator.';
        return '';
    }

    function showError(message) {
        let flag = list.querySelector('.sim-action-error');
        if (!flag) {
            flag = document.createElement('p');
            flag.className = 'sims-note sim-action-error';
            list.prepend(flag);
        }
        flag.textContent = message;
    }

    const following = {};

    function followJob(slug, jobId) {
        if (following[slug] === jobId) return;
        following[slug] = jobId;
        const started = Date.now();
        const path = '/label/api/sims/' + encodeURIComponent(slug) + '/jobs/' + encodeURIComponent(jobId) + '/';
        async function poll() {
            if (following[slug] !== jobId) return;
            let body = null;
            try {
                const resp = await fetch(path, { credentials: 'same-origin', headers: { Accept: 'application/json' } });
                if (resp.ok) body = await resp.json();
            } catch (e) { /* try again */ }
            const state = body && body.job ? body.job.state : 'running';
            if (state === 'running' && Date.now() - started < JOB_GIVE_UP_MS) {
                window.setTimeout(poll, JOB_POLL_MS);
                return;
            }
            delete following[slug];
            await load();
            if (state === 'failed') {
                const lines = (body.job.output || '').trim().split('\n');
                showError(slug + ': ' + (body.job.action || 'action') + ' failed. ' + (lines[lines.length - 1] || ''));
            } else if (state === 'running') {
                showError(slug + ': still working after ' + Math.round(JOB_GIVE_UP_MS / 60000) + ' minutes; reopen Sims to check.');
            }
        }
        window.setTimeout(poll, JOB_POLL_MS);
    }

    async function runAction(button, slug, action, world) {
        const question = confirmText(action, world);
        if (question && !window.confirm(question)) return;
        const label = button.textContent;
        button.disabled = true;
        button.textContent = ACT_BUSY[action];
        const lab = world !== undefined;
        let resp;
        try {
            resp = await fetch('/label/api/sims/' + encodeURIComponent(slug) + '/', {
                method: 'POST',
                credentials: 'same-origin',
                headers: {
                    'Content-Type': 'application/json',
                    Accept: 'application/json',
                    'X-CSRFToken': csrfToken(),
                },
                body: JSON.stringify(lab ? { action: action, reason: 'Sims panel' } : { action: action }),
            });
        } catch (e) {
            button.disabled = false;
            button.textContent = label;
            return;
        }
        if (!resp.ok) {
            button.disabled = false;
            button.textContent = label;
            let message = 'That did not work.';
            try {
                const body = await resp.json();
                if (body && typeof body.error === 'string' && body.error) message = body.error;
            } catch (e) { /* status is enough */ }
            showError(message);
            return;
        }
        if (lab) {
            let body = null;
            try { body = await resp.json(); } catch (e) { /* reload below */ }
            if (body && body.job && typeof body.job.id === 'string') {
                list.querySelectorAll('.sim-act').forEach(function (b) { if (b.closest('.sim-row') === button.closest('.sim-row')) b.disabled = true; });
                followJob(slug, body.job.id);
                return;
            }
        }
        await load();
    }

    async function load() {
        note('Loading simulations…');
        let resp;
        try {
            resp = await fetch('/label/api/sims/?body=' + BODY, {
                credentials: 'same-origin',
                headers: { Accept: 'application/json' },
            });
        } catch (e) {
            note('Could not reach the simulation list.');
            return;
        }
        if (resp.status === 401) {
            let login = '/label/admin/login/?next=/label/3d/search/';
            try {
                const body = await resp.json();
                if (body && typeof body.login_url === 'string' && body.login_url.charAt(0) === '/') login = body.login_url;
            } catch (e) { /* the status is enough */ }
            note('Sign in to open a simulation desktop.', login, 'Sign in');
            return;
        }
        if (resp.status === 403) {
            note('This account cannot open simulation desktops.');
            return;
        }
        if (!resp.ok) {
            note('The simulation list is unavailable.');
            return;
        }
        let data;
        try {
            data = await resp.json();
        } catch (e) {
            note('The simulation list is unavailable.');
            return;
        }
        render(Array.isArray(data.sims) ? data.sims : []);
    }

    btn.addEventListener('click', load);
})();
