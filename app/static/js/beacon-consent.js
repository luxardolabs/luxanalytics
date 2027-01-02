// Copyright (c) 2026 Luxardo Labs
// SPDX-License-Identifier: MIT
//
// LuxAnalytics and the visitor's choice. Copy this file unchanged and load it on every page.
//
// The site says what was chosen by sending one of three events to the document:
//   analytics-accepted   the visitor agreed
//   analytics-declined   the visitor said no, and had not agreed before
//   analytics-withdrawn  the visitor had agreed, and no longer does
// An HTMX site sends them from its consent answer (HX-Trigger); any other dispatches them itself.
// A page that may not be counted has no `lx-beacon` mark, and never gets the script.
(function() {
    'use strict';

    document.addEventListener('analytics-accepted', function() {
        try {
            localStorage.removeItem('lx_withdrawn');
        } catch { /* no storage, so no withdrawal was kept either */ }
        var mark = document.querySelector('meta[name="lx-beacon"]');
        if (!mark) return;
        var tag = document.createElement('script');
        tag.src = mark.content;
        tag.toggleAttribute('data-lx-screen', mark.hasAttribute('data-lx-screen'));
        document.head.append(tag);
    });

    // Ends the counting in every open tab. One still loading the script reads the mark as it starts.
    function withdraw() {
        if (window.lxForget) {
            window.lxForget();
            return;
        }
        try {
            localStorage.removeItem('lx_visitor');
            localStorage.removeItem('lx_session');
            localStorage.removeItem('lx_screen');
            localStorage.setItem('lx_withdrawn', '1');
        } catch { /* no storage, so no id was kept either */ }
    }

    document.addEventListener('analytics-withdrawn', withdraw);

    // Someone who never agreed has nothing to withdraw, and nothing is stored for them. Ids can
    // outlive the cookie that agreed to them, and a browser without cookies never kept one: a script
    // that runs here, or an id in storage, makes it a withdrawal.
    document.addEventListener('analytics-declined', function() {
        try {
            if (!window.lxForget && !localStorage.getItem('lx_visitor') && !localStorage.getItem('lx_session')) return;
        } catch {
            return;
        }
        withdraw();
    });
})();
