// The web beacon: page views, time on page and page timing for one website, sent to LuxAnalytics
// through the site's own domain (docs/web-analytics.md, the wire format included).
//
// What leaves the page: its path, the referrer's host, utm_* tags, screen size, language, time zone,
// timings, and two random ids kept in localStorage. Never a query string, fragment, title or cookie.
// The site prints the script tag only for a visitor it may count; window.lxForget() ends the
// counting and removes the ids, for a visitor who withdraws consent.
(function() {
    'use strict';

    var script = document.currentScript;
    if (!script || !navigator.sendBeacon || navigator.webdriver) return;

    var ENDPOINT = script.src.replace(/b\.js(\?.*)?$/, 'e');
    var VISITOR_KEY = 'lx_visitor';
    var SESSION_KEY = 'lx_session';
    var SESSION_IDLE_MS = 30 * 60 * 1000;
    var LONGEST_PATH = 2000;
    var UTM = ['utm_source', 'utm_medium', 'utm_campaign', 'utm_term', 'utm_content'];

    var stopped = false;
    var view = null;
    // Used when the browser refuses storage: the ids then last as long as the page.
    var memory = {};

    function read(key) {
        try { return localStorage.getItem(key) || memory[key] || null; } catch { return memory[key] || null; }
    }

    function write(key, value) {
        memory[key] = value;
        try { localStorage.setItem(key, value); } catch { /* kept in memory */ }
    }

    function randomId() {
        var bytes = crypto.getRandomValues(new Uint8Array(16));
        return Array.from(bytes, function(b) { return b.toString(16).padStart(2, '0'); }).join('');
    }

    function visitorId() {
        var id = read(VISITOR_KEY);
        if (!/^[0-9a-f]{32}$/.test(id || '')) {
            id = randomId();
            write(VISITOR_KEY, id);
        }
        return id;
    }

    // One visit across tabs, ended by 30 idle minutes. Every call is activity.
    function sessionId() {
        var parts = (read(SESSION_KEY) || '').split('.');
        var fresh = /^[0-9a-f]{32}$/.test(parts[0]) && Date.now() - Number(parts[1]) < SESSION_IDLE_MS;
        var id = fresh ? parts[0] : randomId();
        write(SESSION_KEY, id + '.' + Date.now());
        return id;
    }

    function send(session, event) {
        var body = JSON.stringify({
            visitor_id: visitorId(),
            session_id: session,
            screen_resolution: screen.width + 'x' + screen.height,
            locale: navigator.language,
            timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
            events: [event]
        });
        var blob = new Blob([body], { type: 'application/json' });
        navigator.sendBeacon(ENDPOINT, blob);
    }

    function newEvent(type) {
        return { id: randomId(), type: type, view_id: view.id, timestamp: new Date().toISOString(), path: view.path };
    }

    // ── Page timing: the page load's own, so only its first view carries it ──

    var timing = {};

    function observe(type, options, each) {
        try {
            var observer = new PerformanceObserver(function(list) { list.getEntries().forEach(each); });
            observer.observe(Object.assign({ type: type, buffered: true }, options));
        } catch { /* a browser without this entry type sends no such timing */ }
    }

    observe('largest-contentful-paint', {}, function(entry) { timing.lcp_ms = entry.startTime; });

    // Cumulative layout shift: the worst burst of shifts, each within 1 s of the last, 5 s at most.
    var burst = { value: 0, first: 0, last: 0 };
    observe('layout-shift', {}, function(entry) {
        if (entry.hadRecentInput) return;
        if (entry.startTime - burst.last > 1000 || entry.startTime - burst.first > 5000) {
            burst = { value: 0, first: entry.startTime, last: 0 };
        }
        burst.value += entry.value;
        burst.last = entry.startTime;
        timing.cls = Math.max(timing.cls || 0, burst.value);
    });

    // Interaction to next paint: the slowest interaction, one in fifty left out as an outlier.
    var interactions = {};
    observe('event', { durationThreshold: 40 }, function(entry) {
        if (!entry.interactionId) return;
        interactions[entry.interactionId] = Math.max(interactions[entry.interactionId] || 0, entry.duration);
        var slowest = Object.values(interactions).sort(function(a, b) { return b - a; });
        var total = performance.interactionCount || slowest.length;
        timing.inp_ms = slowest[Math.min(slowest.length - 1, Math.floor(total / 50))];
    });

    function pageTiming() {
        var load = performance.getEntriesByType('navigation')[0];
        if (load) {
            if (load.responseStart > 0) timing.ttfb_ms = load.responseStart;
            if (load.loadEventEnd > 0) timing.load_ms = load.loadEventEnd;
        }
        return timing;
    }

    // ── Views ──

    function open(first) {
        if (stopped) return;
        view = {
            id: randomId(),
            path: location.pathname.slice(0, LONGEST_PATH),
            session: sessionId(),
            first: first,
            visibleSince: document.visibilityState === 'visible' ? performance.now() : null
        };
        var event = newEvent('view');
        if (first) {
            var query = new URLSearchParams(location.search);
            UTM.forEach(function(tag) {
                if (query.get(tag)) event[tag] = query.get(tag).slice(0, 200);
            });
            try {
                var from = new URL(document.referrer).hostname;
                if (from !== location.hostname) event.referrer_host = from;
            } catch { /* no referrer */ }
        }
        send(view.session, event);
    }

    // The time visible since the last call; a page never shown since then has nothing to say.
    function leave() {
        if (stopped || !view || view.visibleSince === null) return;
        var event = newEvent('leave');
        event.visible_ms = performance.now() - view.visibleSince;
        view.visibleSince = null;
        if (view.first) Object.assign(event, pageTiming());
        sessionId();
        send(view.session, event);
    }

    function navigated() {
        if (stopped || !view || location.pathname.slice(0, LONGEST_PATH) === view.path) return;
        leave();
        open(false);
    }

    function start() {
        if (stopped) return;
        open(true);

        document.addEventListener('visibilitychange', function() {
            if (document.visibilityState === 'hidden') return leave();
            if (stopped) return;
            // Back after 30 idle minutes is a new visit, which begins with a view.
            if (sessionId() !== view.session) return open(false);
            if (view.visibleSince === null) view.visibleSince = performance.now();
        });
        window.addEventListener('pagehide', leave);
        // The Back button restored this page whole: no script ran again, so count the view here.
        window.addEventListener('pageshow', function(event) { if (event.persisted) open(false); });

        // HTMX and single-page navigation change the URL without loading a page.
        var push = history.pushState;
        history.pushState = function() {
            var result = push.apply(this, arguments);
            navigated();
            return result;
        };
        window.addEventListener('popstate', navigated);
    }

    window.lxForget = function() {
        stopped = true;
        memory = {};
        try {
            localStorage.removeItem(VISITOR_KEY);
            localStorage.removeItem(SESSION_KEY);
        } catch { /* nothing was stored */ }
    };

    // A page the browser prepares ahead of a click is a view only once it is shown.
    if (document.prerendering) document.addEventListener('prerenderingchange', start, { once: true });
    else start();
})();
