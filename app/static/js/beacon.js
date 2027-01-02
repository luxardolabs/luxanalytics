// The web beacon: page views, time on page and page timing for one website, sent to LuxAnalytics
// through the site's own domain (docs/web-analytics.md, the wire format included).
//
// What leaves the page: its path and HTTP status, the referrer's host, utm_* tags, screen size,
// language, time zone, timings, how far it was scrolled, what the visitor did there (another site's
// host, a file's path, a name the site gave an action, a form sent, a rage click, a script error's
// type and place), and two random ids kept in localStorage. Never a query string, fragment, title,
// cookie, link address or text, anything typed, or an error's message.
// On a screen with nobody at it (the tag's data-lx-screen: a kiosk, a display on a wall) none of that is
// sent, only which pages were up and for how long, once an hour.
// The site prints the script tag only for a visitor it may count. window.lxForget(), for a visitor
// who withdraws consent, ends the counting, removes the ids and leaves a mark: a page printed before
// the withdrawal still holds the tag, and Back or a prefetch can start it afterwards. The site
// removes the mark (lx_withdrawn) when the visitor agrees again.
(function() {
    'use strict';

    var VISITOR_KEY = 'lx_visitor';
    var SESSION_KEY = 'lx_session';
    var SCREEN_KEY = 'lx_screen';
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
            localStorage.removeItem(SCREEN_KEY);
            localStorage.setItem(WITHDRAWN_KEY, '1');
        } catch { /* no storage, so no id was kept either */ }
    };

    // Leaves this browser out of the counting, or with false counts it again from the next page.
    window.lxIgnore = function(ignore) {
        if (ignore !== false) document.dispatchEvent(new Event('lx:forget'));
        try {
            if (ignore === false) localStorage.removeItem(IGNORE_KEY);
            else localStorage.setItem(IGNORE_KEY, '1');
        } catch { /* no storage: only this page is left out */ }
    };

    // What the site itself names: window.lxAction('Signed up'). Does nothing where nobody is counted.
    window.lxAction = window.lxAction || function() {};

    var script = document.currentScript;
    if (!script || !navigator.sendBeacon || navigator.webdriver) return;

    // A tag met twice (htmx swaps a body back in, a layout includes it twice) counts once. One that is
    // not the last one's kind, a screen's after a person's or the reverse, ends that one's counting.
    var KIND = script.hasAttribute('data-lx-screen') ? 'screen' : 'person';
    if (window.lxCounting === KIND) return;
    if (window.lxCounting) document.dispatchEvent(new Event('lx:forget'));
    window.lxCounting = KIND;

    var ENDPOINT = script.src.replace(/b\.js(\?.*)?$/, 'e');
    var SESSION_IDLE_MS = 30 * 60 * 1000;
    var LONGEST_PATH = 2000;
    var UTM = ['utm_source', 'utm_medium', 'utm_campaign', 'utm_term', 'utm_content'];

    var stopped = false;
    var view = null;
    // Used when the browser refuses storage: the ids then last as long as the page.
    var memory = {};
    // Events waiting to go out in one post, all of one visitor's visit.
    var queue = [];
    var MOST_QUEUED = 10;
    var QUEUE_MS = 2000;
    var due = null;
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
        if (stopped) return;
        stopped = true;
        memory = {};
        queue = [];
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

    // What a visitor does goes out together, a moment later: one post for each click would use up
    // the requests one address may make, and cost it page views. A page view or a departure takes
    // what waits with it at once.
    function send(session, event) {
        if (queue.length && queue[0].session !== session) flush();
        queue.push({ session: session, visitor: visitorId(), event: event });
        if (event.type === 'view' || event.type === 'leave' || queue.length >= MOST_QUEUED) flush();
        else if (!due) due = setTimeout(flush, QUEUE_MS);
    }

    function flush() {
        clearTimeout(due);
        due = null;
        var waiting = queue;
        queue = [];
        // Withdrawn since, or withdrawn and agreed again: what waited was the old visitor's.
        if (!waiting.length || forgotten() || visitorId() !== waiting[0].visitor) return;
        post(waiting[0].session, waiting.map(function(each) { return each.event; }));
    }

    // Whether the browser took it: it refuses one when too much is under way.
    function post(session, events) {
        var body = JSON.stringify(Object.assign({
            visitor_id: visitorId(),
            // False when the browser refuses storage: the next page is then a new visitor.
            visitor_kept: Boolean(stored),
            session_id: session,
            beacon_version: VERSION,
            events: events
        }, KIND === 'person' && {
            screen_resolution: screen.width + 'x' + screen.height,
            locale: navigator.language,
            timezone: Intl.DateTimeFormat().resolvedOptions().timeZone
        }));
        var blob = new Blob([body], { type: 'application/json' });
        return navigator.sendBeacon(ENDPOINT, blob);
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

    // The deepest point in view so far, and the page's height then: a page can grow as it is read.
    // An open menu often pins the body to stop the scrolling: the body still has its full height.
    function measure() {
        view.deepest = Math.max(view.deepest, window.scrollY + window.innerHeight);
        view.height = Math.max(document.documentElement.scrollHeight, document.body ? document.body.scrollHeight : 0);
    }

    function open(first) {
        if (forgotten()) return;
        view = {
            id: randomId(),
            path: location.pathname.slice(0, LONGEST_PATH),
            session: sessionId(),
            visitor: visitorId(),
            first: first,
            // After a move without a page load, the last page is still there and may still be
            // scrolling: this one is measured once the visitor touches it, or when they leave.
            settled: first,
            deepest: 0,
            height: 0,
            visibleSince: document.visibilityState === 'visible' ? performance.now() : null
        };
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
    // `moved`: the address has changed, so what is on the page may be the next one's; after `popstate`
    // it often is, since the site heard of it first.
    function leave(moved) {
        if (!view || view.visibleSince === null || forgotten()) return;
        var event = newEvent('leave');
        event.visible_ms = performance.now() - view.visibleSince;
        view.visibleSince = null;
        if (!moved || (!view.height && moved !== 'popstate')) measure();
        if (view.height) event.scroll_pct = Math.min(100, Math.round(view.deepest / view.height * 100));
        // Withdrawn and agreed again since: this view was the old visitor's, and stays unlinked.
        if (visitorId() !== view.visitor) return;
        if (view.first) Object.assign(event, pageTiming());
        sessionId();
        send(view.session, event);
    }

    function navigated(how) {
        if (stopped || !view || location.pathname.slice(0, LONGEST_PATH) === view.path) return;
        leave(how);
        open(false);
    }

    // ── What the visitor did ──

    // The file types Plausible and Google Analytics count as downloads.
    var FILES = /\.(pdf|xlsx?|docx?|txt|rtf|csv|exe|key|pps|pptx?|7z|pkg|dmg|rar|gz|zip|avi|mov|mp4|mpe?g|wmv|midi?|mp3|wav|wma)$/i;
    // A page in trouble says so a few times, not for ever.
    var MOST_TROUBLES = 5;
    var rages = 0;
    var errors = [];

    // `passive`: the page did it, not the visitor, so it neither keeps a visit alive nor begins one.
    function did(type, fields, passive) {
        if (!view || forgotten()) return;
        if (visitorId() !== view.visitor) return;
        // Something done after 30 idle minutes is a new visit, which begins with a view.
        if (!passive && sessionId() !== view.session) {
            leave();
            open(false);
        }
        send(view.session, Object.assign(newEvent(type), fields));
    }

    function name(value) {
        return Array.from(String(value || '').trim()).slice(0, 100).join('') || undefined;
    }

    // The innermost element of the event that `is` true of, open shadow roots included.
    function closest(event, is) {
        return event.composedPath().find(function(node) { return node instanceof Element && is(node); });
    }

    function isNamed(element) { return element.hasAttribute('data-lx-action'); }

    // A form's name is for when it is sent, not for what is clicked inside it.
    function labelOf(element) {
        return element && element.localName !== 'form' ? name(element.getAttribute('data-lx-action')) : undefined;
    }

    // Where a link leads. An SVG link holds its address in an object, relative to the page.
    function addressOf(link) {
        try { return new URL(typeof link.href === 'string' ? link.href : link.href.baseVal, document.baseURI); } catch { return null; }
    }

    // A click on a label's text, until it is known whether the browser follows it with its own click on
    // the label's control, which it does within the same task. The two are one, and the control's says
    // what was done. No second click comes from a disabled control, or a button inside the label.
    var onLabel = null;

    // More than three clicks on one element within a second, made by a pointer. A burst counts once,
    // and ends with a second's rest or a click elsewhere.
    var clicks = [];
    var raging = false;
    function rage(element, label) {
        // Of a closed shadow root only the host is known, and it can hold many buttons.
        if (element.localName.includes('-')) return;
        var now = performance.now();
        clicks = clicks.filter(function(click) { return click.element === element && now - click.at < 1000; });
        if (!clicks.length) raging = false;
        clicks.push({ element: element, at: now });
        if (raging || clicks.length < 4) return;
        raging = true;
        if (++rages <= MOST_TROUBLES) did('rage_click', { element: element.localName, label: label });
    }

    function clicked(event) {
        var element = event.composedPath()[0];
        // Button 1 opens a link in a new tab; the others open nothing.
        if (!(element instanceof Element) || event.button > 1) return;
        var link = closest(event, function(node) { return (node.localName === 'a' || node.localName === 'area') && node.href; });
        if (event.button === 1 && !link) return;
        var byPointer = event.button === 0 && event.isTrusted && event.detail > 0;
        if (onLabel && onLabel.control === element) {
            clearTimeout(onLabel.alone);
            byPointer = onLabel.byPointer;
            onLabel = null;
        }
        // Read now: the event forgets its path once it is over.
        var label = labelOf(closest(event, isNamed));
        function count() {
            onLabel = null;
            if (byPointer) rage(element, label);
            if (label) did('action', { label: label });
        }
        var text = closest(event, function(node) { return node.localName === 'label'; });
        // A link in the label is followed instead, and may end the page.
        if (text && text.control && text.control !== element && !link) {
            onLabel = { control: text.control, byPointer: byPointer, alone: setTimeout(safely(count), 0) };
            return;
        }
        count();
        if (link) followed(link, addressOf(link), label);
    }

    function followed(link, to, label) {
        if (!to || !/^https?:$/.test(to.protocol)) return;
        if (to.hostname !== location.hostname) return did('link', { link_host: to.hostname, label: label });
        var saved = link.hasAttribute('download');
        // A place on this same page is no file, whatever the page is called.
        if (saved || (FILES.test(to.pathname) && to.pathname !== location.pathname)) {
            did('download', { file: to.pathname.slice(0, 500), label: label });
        }
    }

    // A form placed inside a component is heard by the component's root and by the page.
    var submits = new WeakSet();
    function submitted(event) {
        var form = event.target;
        // A component can pass on its form's event as its own.
        if (!(form instanceof HTMLFormElement) || submits.has(event)) return;
        submits.add(event);
        var method = (event.submitter && event.submitter.getAttribute('formmethod')) || form.getAttribute('method') || '';
        // It closes a dialog, and sends nothing.
        if (method.toLowerCase() === 'dialog') return;
        did('form', { label: name(form.getAttribute('data-lx-action')) });
    }

    // The visitor touched the page. A form in a shadow root tells only that root it was sent, so each
    // root is listened to from the first time it is used.
    var roots = new WeakSet();
    function touched(event) {
        if (view) {
            view.settled = true;
            // The page as it was when a link on it was pressed, before the next one is drawn.
            if (event.type === 'pointerdown' || event.type === 'keydown') measure();
        }
        event.composedPath().forEach(function(node) {
            if (!(node instanceof ShadowRoot) || roots.has(node)) return;
            roots.add(node);
            node.addEventListener('submit', safely(submitted), true);
        });
    }

    // The site's own code never fails because of the counting.
    function safely(each) {
        return function(event) { try { each(event); } catch { /* this one is lost */ } };
    }

    // Code can throw anything, a person's record or a file included, and give an error any name: only
    // what reads as a type is sent, and the server keeps only the types browsers define.
    function typeOf(error) {
        var real = error instanceof Error || error instanceof DOMException;
        return real && /^[A-Za-z_$][\w$]{0,99}$/.test(error.name) ? error.name : 'Error';
    }

    // The place of an error: the script's path on this site, or the host of another's.
    function failed(error, address, line) {
        var from;
        if (address) {
            var url = new URL(address, location.href);
            // A browser extension's error is not the site's.
            if (!/^https?:$/.test(url.protocol)) return;
            from = url.hostname === location.hostname ? url.pathname.slice(0, 500) : url.hostname;
        }
        var fields = { error_type: typeOf(error), file: from, line: line || undefined };
        var key = JSON.stringify(fields);
        if (errors.includes(key) || errors.length >= MOST_TROUBLES) return;
        errors.push(key);
        did('error', fields, true);
    }

    function watch() {
        // The site's own listeners come first: an error they dealt with is no trouble.
        function unhandled(each) {
            return safely(function(event) {
                setTimeout(safely(function() { if (!event.defaultPrevented) each(event); }), 0);
            });
        }
        window.lxAction = safely(function(label) { if (name(label)) did('action', { label: name(label) }); });
        document.addEventListener('click', safely(clicked), true);
        document.addEventListener('auxclick', safely(clicked), true);
        document.addEventListener('submit', safely(submitted), true);
        window.addEventListener('scroll', safely(function() { if (view && view.settled) measure(); }), { passive: true });
        ['pointerdown', 'mousedown', 'touchmove', 'wheel', 'keydown'].forEach(function(type) {
            document.addEventListener(type, safely(touched), { capture: true, passive: true });
        });
        window.addEventListener('error', unhandled(function(event) {
            // The browser's notice that a layout took another frame, which nothing has to fix.
            if (/^ResizeObserver loop/.test(event.message)) return;
            failed(event.error, event.filename, event.lineno);
        }));
        window.addEventListener('unhandledrejection', unhandled(function(event) { failed(event.reason); }));
    }

    // ── A screen with nobody at it ──

    // Its pages can change every few seconds for weeks, so the time each was up is added up in the
    // browser, from one page to the next, and sent together.
    var SCREEN_MS = 60 * 60 * 1000;
    var TICK_MS = 60 * 1000;
    // The server takes no longer time in one event, and windows of one browser add up in one record.
    var MOST_SHOWN_MS = 60 * 60 * 1000;
    // A browser lets only so much be under way at once.
    var MOST_PAGES = 100;

    function showing() {
        var path = location.pathname.slice(0, LONGEST_PATH);
        var since = inSight();

        function inSight() {
            return document.visibilityState === 'visible' ? performance.now() : null;
        }

        function kept() {
            try {
                var all = JSON.parse(read(SCREEN_KEY));
                if (all.since <= Date.now() && all.pages.constructor === Object) return all;
            } catch { /* none yet, or not ours */ }
            return { since: Date.now(), pages: {} };
        }

        function send(all) {
            var waiting = [];
            Object.keys(all.pages).forEach(function(each) {
                var events = [];
                for (var left = all.pages[each]; left > 0; left -= MOST_SHOWN_MS) {
                    events.push({ id: randomId(), type: 'shown', view_id: randomId(), timestamp: new Date().toISOString(), path: each, shown_ms: Math.min(left, MOST_SHOWN_MS) });
                }
                waiting.push({ path: each, events: events });
            });
            while (waiting.length) {
                var some = waiting.splice(0, MOST_QUEUED);
                // What the browser does not take now waits for the next minute.
                if (!post(randomId(), some.flatMap(function(one) { return one.events; }))) return;
                some.forEach(function(one) { delete all.pages[one.path]; });
            }
            all.since = Date.now();
        }

        // `last`: this page is going, and a browser that refuses storage remembers nothing after it.
        function add(last) {
            if (forgotten()) return;
            var all = kept();
            if (since !== null) {
                // A machine that slept was not showing anything.
                var shown = Math.min(performance.now() - since, 2 * TICK_MS);
                all.pages[path] = Math.round((all.pages[path] || 0) + shown);
            }
            path = location.pathname.slice(0, LONGEST_PATH);
            since = inSight();
            visitorId();
            if (Date.now() - all.since >= SCREEN_MS || Object.keys(all.pages).length >= MOST_PAGES || (last && !stored)) send(all);
            write(SCREEN_KEY, JSON.stringify(all));
        }

        setInterval(safely(function() { add(false); }), TICK_MS);
        document.addEventListener('visibilitychange', safely(function() {
            if (document.visibilityState === 'hidden') add(true);
            else since = inSight();
        }));
        window.addEventListener('pagehide', safely(function() { add(true); since = null; }));
        window.addEventListener('pageshow', safely(function(event) { if (event.persisted) since = inSight(); }));
        moved(safely(function() { add(false); }));
    }

    // HTMX and single-page navigation change the URL without loading a page.
    function moved(then) {
        var push = history.pushState;
        history.pushState = function() {
            var result = push.apply(this, arguments);
            // The site's own navigation never fails because of the counting.
            then('push');
            return result;
        };
        window.addEventListener('popstate', function() { then('popstate'); });
    }

    // Between the browser putting this page away whole and showing it again.
    var putAway = false;

    function start() {
        if (forgotten()) return;
        if (KIND === 'screen') return showing();
        open(true);
        watch();

        document.addEventListener('visibilitychange', function() {
            if (document.visibilityState === 'hidden') {
                leave();
                return flush();
            }
            // Restored by the Back button: pageshow, which follows, counts the view.
            if (putAway || forgotten()) return;
            // Back after 30 idle minutes is a new visit, which begins with a view.
            if (sessionId() !== view.session) return open(false);
            if (view.visibleSince === null) view.visibleSince = performance.now();
        });
        window.addEventListener('pagehide', function(event) {
            putAway = event.persisted;
            leave();
            flush();
        });
        // The Back button restored this page whole: no script ran again, so count the view here.
        window.addEventListener('pageshow', function(event) {
            putAway = false;
            if (event.persisted) open(false);
        });

        moved(safely(navigated));
    }

    // A page the browser prepares ahead of a click is a view only once it is shown.
    if (document.prerendering) document.addEventListener('prerenderingchange', start, { once: true });
    else start();
})();
