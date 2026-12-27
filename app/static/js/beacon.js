// The web beacon: page views, time on page and page timing for one website, sent to LuxAnalytics
// through the site's own domain (docs/web-analytics.md, the wire format included).
//
// What leaves the page: its path and HTTP status, the referrer's host, utm_* tags, screen size,
// language, time zone, timings, how far it was scrolled, what the visitor did there (another site's
// host, a file's path, a name the site gave an action, a form sent, a rage click, a script error's
// type and place), and two random ids kept in localStorage. Never a query string, fragment, title,
// cookie, link address or text, anything typed, or an error's message.
// The site prints the script tag only for a visitor it may count. window.lxForget(), for a visitor
// who withdraws consent, ends the counting, removes the ids and leaves a mark: a page printed before
// the withdrawal still holds the tag, and Back or a prefetch can start it afterwards. The site
// removes the mark (lx_withdrawn) when the visitor agrees again.
(function() {
    'use strict';

    var VISITOR_KEY = 'lx_visitor';
    var SESSION_KEY = 'lx_session';
    var WITHDRAWN_KEY = 'lx_withdrawn';
    // Set by lxIgnore() in the browsers of the site's own people. Consent does not touch it.
    var IGNORE_KEY = 'lx_ignore';
    // Rises when what is measured changes meaning, so stored events can be told apart.
    var VERSION = 1;

    // Defined first, whatever the browser: the site's consent button calls it.
    window.lxForget = function() {
        document.dispatchEvent(new Event('lx:forget'));
        try {
            localStorage.removeItem(VISITOR_KEY);
            localStorage.removeItem(SESSION_KEY);
            localStorage.setItem(WITHDRAWN_KEY, '1');
        } catch { /* no storage, so no id was kept either */ }
    };

    // Leaves this browser out of the counting, or with false counts it again from the next page.
    window.lxIgnore = function(ignore) {
        if (ignore === false) return localStorage.removeItem(IGNORE_KEY);
        localStorage.setItem(IGNORE_KEY, '1');
        document.dispatchEvent(new Event('lx:forget'));
    };

    // What the site itself names: window.lxAction('Signed up'). Does nothing where nobody is counted.
    window.lxAction = window.lxAction || function() {};

    var script = document.currentScript;
    if (!script || !navigator.sendBeacon || navigator.webdriver) return;

    // A tag met twice (htmx swaps a body back in, a layout includes it twice) counts once.
    if (window.lxCounting) return;
    window.lxCounting = true;

    var ENDPOINT = script.src.replace(/b\.js(\?.*)?$/, 'e');
    var SESSION_IDLE_MS = 30 * 60 * 1000;
    var LONGEST_PATH = 2000;
    var UTM = ['utm_source', 'utm_medium', 'utm_campaign', 'utm_term', 'utm_content'];

    var stopped = false;
    var view = null;
    // Used when the browser refuses storage: the ids then last as long as the page.
    var memory = {};
    // The visitor id this page found or made, once it is known to be in storage.
    var stored = null;

    // Consent was withdrawn, here, in another tab or on a page opened after this one, or the visitor
    // cleared the site's data. This page then sends nothing more.
    function forgotten() {
        if (stopped) return true;
        try {
            if (localStorage.getItem(WITHDRAWN_KEY) || localStorage.getItem(IGNORE_KEY)) stop();
            else if (stored && !localStorage.getItem(VISITOR_KEY)) stop();
        } catch { /* storage closed since: the ids are in memory */ }
        return stopped;
    }

    document.addEventListener('lx:forget', stop);

    function stop() {
        stopped = true;
        memory = {};
        window.lxCounting = false;
    }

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
        try { if (localStorage.getItem(VISITOR_KEY) === id) stored = id; } catch { /* in memory only */ }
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
            // False when the browser refuses storage: the next page is then a new visitor.
            visitor_kept: Boolean(stored),
            session_id: session,
            beacon_version: VERSION,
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

    // A page prepared ahead of the click counts its time from when it was shown.
    function sinceShown(time) {
        var load = performance.getEntriesByType('navigation')[0];
        return Math.max(0, time - ((load && load.activationStart) || 0));
    }

    // When the page was first out of sight. What is painted after that waited for the visitor, not
    // for the page: opened in a background tab, it would report the minutes until it was looked at.
    var firstHidden = Infinity;
    if (document.visibilityState === 'hidden' && !document.prerendering) firstHidden = 0;
    performance.getEntriesByType('visibility-state').forEach(function(entry) {
        if (entry.name === 'hidden' && !document.prerendering) firstHidden = Math.min(firstHidden, entry.startTime);
    });
    document.addEventListener('visibilitychange', function(event) {
        if (document.visibilityState === 'hidden') firstHidden = Math.min(firstHidden, event.timeStamp);
    });

    observe('largest-contentful-paint', {}, function(entry) {
        if (entry.startTime < firstHidden) timing.lcp_ms = sinceShown(entry.startTime);
    });

    observe('paint', {}, function(entry) {
        if (entry.name === 'first-contentful-paint' && entry.startTime < firstHidden) timing.fcp_ms = sinceShown(entry.startTime);
    });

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
            if (load.responseStart > 0) timing.ttfb_ms = sinceShown(load.responseStart);
            if (load.loadEventEnd > 0) timing.load_ms = sinceShown(load.loadEventEnd);
        }
        return timing;
    }

    // ── Views ──

    // The deepest part of the page that has been in view, in percent of its height.
    function reached() {
        var root = document.documentElement;
        var height = Math.max(root.scrollHeight, 1);
        return Math.min(100, Math.round((window.scrollY + window.innerHeight) / height * 100));
    }

    function open(first) {
        if (forgotten()) return;
        view = {
            id: randomId(),
            path: location.pathname.slice(0, LONGEST_PATH),
            session: sessionId(),
            visitor: visitorId(),
            first: first,
            visibleSince: document.visibilityState === 'visible' ? performance.now() : null
        };
        view.scrolled = reached();
        var event = newEvent('view');
        if (first) {
            var load = performance.getEntriesByType('navigation')[0];
            if (load && load.responseStatus) event.status = load.responseStatus;
            var query = new URLSearchParams(location.search);
            UTM.forEach(function(tag) {
                if (query.get(tag)) event[tag] = Array.from(query.get(tag)).slice(0, 200).join('');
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
        if (!view || view.visibleSince === null || forgotten()) return;
        var event = newEvent('leave');
        event.visible_ms = performance.now() - view.visibleSince;
        view.visibleSince = null;
        event.scroll_pct = view.scrolled;
        // Withdrawn and agreed again since: this view was the old visitor's, and stays unlinked.
        if (visitorId() !== view.visitor) return;
        if (view.first) Object.assign(event, pageTiming());
        sessionId();
        send(view.session, event);
    }

    function navigated() {
        if (stopped || !view || location.pathname.slice(0, LONGEST_PATH) === view.path) return;
        leave();
        open(false);
    }

    // ── What the visitor did ──

    // The file types Plausible and Google Analytics count as downloads.
    var FILES = /\.(pdf|xlsx?|docx?|txt|rtf|csv|exe|key|pps|pptx?|7z|pkg|dmg|rar|gz|zip|avi|mov|mp4|mpe?g|wmv|midi?|mp3|wav|wma)$/i;
    // A page stuck in a loop reports its trouble a few times, not for ever.
    var MOST_TROUBLES = 5;
    var troubles = {};

    function did(type, fields) {
        if (!view || forgotten()) return;
        if (visitorId() !== view.visitor) return;
        // Something done after 30 idle minutes is a new visit, which begins with a view.
        if (sessionId() !== view.session) open(false);
        send(view.session, Object.assign(newEvent(type), fields));
    }

    function trouble(type, fields) {
        troubles[type] = (troubles[type] || 0) + 1;
        if (troubles[type] <= MOST_TROUBLES) did(type, fields);
    }

    function name(value) {
        return Array.from(String(value || '').trim()).slice(0, 100).join('') || undefined;
    }

    function named(element) {
        return element && name(element.getAttribute('data-lx-action'));
    }

    // More than three clicks on one element within a second.
    var clicks = [];
    function rage(element) {
        var now = performance.now();
        clicks = clicks.filter(function(click) { return click.element === element && now - click.at < 1000; });
        clicks.push({ element: element, at: now });
        if (clicks.length === 4) trouble('rage_click', { element: element.localName, label: named(element.closest('[data-lx-action]')) });
    }

    function clicked(event) {
        var element = event.target;
        // Button 1 opens a link in a new tab; the others open nothing.
        if (!(element instanceof Element) || event.button > 1) return;
        if (event.button === 0) rage(element);
        var action = element.closest('[data-lx-action]');
        var label = named(action);
        // A form's own name is for when it is sent, not for every click inside it.
        if (label && action.localName !== 'form') did('action', { label: label });
        var link = element.closest('a[href]');
        if (!link || !/^https?:$/.test(link.protocol || '')) return;
        if (link.hostname !== location.hostname) did('link', { link_host: link.hostname, label: label });
        else if (link.hasAttribute('download') || FILES.test(link.pathname)) did('download', { file: link.pathname.slice(0, 500), label: label });
    }

    // The place of an error: the script's path on this site, or the host of another's.
    function failed(error, address, line) {
        var from;
        try {
            var url = new URL(address);
            // A browser extension's error is not the site's.
            if (!/^https?:$/.test(url.protocol)) return;
            from = url.hostname === location.hostname ? url.pathname.slice(0, 500) : url.hostname;
        } catch { /* a rejected promise names no script */ }
        trouble('error', { error_type: name(error && error.name) || 'Error', file: from, line: line || undefined });
    }

    function watch() {
        // The site's own code never fails because of the counting.
        function safely(each) {
            return function(event) { try { each(event); } catch { /* this one is lost */ } };
        }
        window.lxAction = safely(function(label) { if (name(label)) did('action', { label: name(label) }); });
        document.addEventListener('click', safely(clicked), true);
        document.addEventListener('auxclick', safely(clicked), true);
        document.addEventListener('submit', safely(function(event) { did('form', { label: named(event.target) }); }), true);
        window.addEventListener('scroll', safely(function() { if (view) view.scrolled = Math.max(view.scrolled, reached()); }), { passive: true });
        window.addEventListener('error', safely(function(event) { failed(event.error, event.filename, event.lineno); }));
        window.addEventListener('unhandledrejection', safely(function(event) { failed(event.reason); }));
    }

    // Between the browser putting this page away whole and showing it again.
    var putAway = false;

    function start() {
        if (forgotten()) return;
        open(true);
        watch();

        document.addEventListener('visibilitychange', function() {
            if (document.visibilityState === 'hidden') return leave();
            // Restored by the Back button: pageshow, which follows, counts the view.
            if (putAway || forgotten()) return;
            // Back after 30 idle minutes is a new visit, which begins with a view.
            if (sessionId() !== view.session) return open(false);
            if (view.visibleSince === null) view.visibleSince = performance.now();
        });
        window.addEventListener('pagehide', function(event) {
            putAway = event.persisted;
            leave();
        });
        // The Back button restored this page whole: no script ran again, so count the view here.
        window.addEventListener('pageshow', function(event) {
            putAway = false;
            if (event.persisted) open(false);
        });

        // HTMX and single-page navigation change the URL without loading a page.
        var push = history.pushState;
        history.pushState = function() {
            var result = push.apply(this, arguments);
            // The site's own navigation never fails because of the counting.
            try { navigated(); } catch { /* this view is lost */ }
            return result;
        };
        window.addEventListener('popstate', navigated);
    }

    // A page the browser prepares ahead of a click is a view only once it is shown.
    if (document.prerendering) document.addEventListener('prerenderingchange', start, { once: true });
    else start();
})();
