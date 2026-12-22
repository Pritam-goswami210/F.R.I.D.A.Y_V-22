// F.R.I.D.A.Y. visual briefing: information panel + independent cursor.
// The cursor is a drawn DOM/SVG element inside the panel. It never touches
// the real mouse pointer. Movement is the ITACHI V2 rule: 0.7 s quintic
// smoothstep lerp between targets plus a 28 px vertical arc, animated by rAF
// only while a move is in flight (event-driven, no idle loop).
(function () {
    'use strict';

    const MOVE_MS = 700;
    const ARC_PX = 28;
    // Tip sits 30 px inside the card's right edge so the dart, ring and FRIDAY
    // chip all stay within the lit card (ITACHI uses 24 px; its label is wider-spaced).
    const SPOT_INSET = 30;
    const SPOT_FRACTION = 0.42;

    function clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }
    function ease(q) { return q * q * q * (q * (q * 6 - 15) + 10); }

    function prefersReducedMotion() {
        return typeof window.matchMedia === 'function' &&
            window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    }

    function el(tag, className, text) {
        const node = document.createElement(tag);
        if (className) node.className = className;
        if (text !== undefined && text !== null) node.textContent = text;
        return node;
    }

    let panel = null;
    let stage = null;
    let cursor = null;
    let label = null;
    let imagesEl = null;
    let tabsEl = null;
    let cardsEl = null;
    let titleEl = null;
    let lineEl = null;
    let tourTimer = null;
    let rafId = 0;
    let observer = null;

    let doc = null;          // normalized briefing currently shown
    let activeTab = 0;
    let activeCard = -1;
    let activeImage = -1;    // gallery stop: the lit photograph, or -1
    let tourIndex = -1;      // flat index into the tour sequence
    let tourSeq = [];        // [{image} | {tab, card}]
    let tourActive = false;

    // Cursor position in stage-local design pixels.
    let pos = { x: 0, y: 0 };
    let move = null;         // {from, to, start}

    function ensureDom() {
        if (panel) return true;
        panel = document.getElementById('briefing-panel');
        if (!panel) return false;
        panel.textContent = '';
        panel.classList.add('briefing-panel');
        // A close still animating out is cancelled by rebuilding in place.
        panel.classList.remove('briefing-exit');
        stage = el('div', 'briefing-stage');
        panel.appendChild(stage);

        // The glass sheet that runs down out of the rail on entrance (and
        // sweeps back up on exit) - ITACHI's Panel.Draw, cues panel.lock/glass.
        panel.appendChild(el('span', 'briefing-glass'));

        // Gallery first, like ITACHI: photographs stand at the top of the panel.
        imagesEl = el('div', 'briefing-images');
        stage.appendChild(imagesEl);

        const head = el('div', 'briefing-head');
        const headings = el('div', 'briefing-headings');
        titleEl = el('div', 'briefing-title');
        lineEl = el('div', 'briefing-line');
        headings.appendChild(titleEl);
        headings.appendChild(lineEl);
        const closeBtn = el('button', 'briefing-close', 'CLOSE');
        closeBtn.type = 'button';
        closeBtn.setAttribute('aria-label', 'Close visual briefing');
        closeBtn.addEventListener('click', () => BriefingSystem.hide());
        head.appendChild(headings);
        head.appendChild(closeBtn);
        stage.appendChild(head);

        tabsEl = el('div', 'briefing-tabs');
        tabsEl.setAttribute('role', 'tablist');
        stage.appendChild(tabsEl);

        cardsEl = el('div', 'briefing-cards');
        stage.appendChild(cardsEl);

        // Cursor: dart tip anchored at the local origin of its translate.
        cursor = el('div', 'friday-cursor');
        cursor.setAttribute('aria-hidden', 'true');
        const glow = el('span', 'fc-glow');
        const ring = el('span', 'fc-ring');
        const NS = 'http://www.w3.org/2000/svg';
        const svg = document.createElementNS(NS, 'svg');
        svg.setAttribute('class', 'fc-dart');
        svg.setAttribute('viewBox', '0 0 26 26');
        const dart = document.createElementNS(NS, 'path');
        // Tip at (1,1); wings sweep down-right so the card text stays clear.
        dart.setAttribute('d', 'M1 1 L24 10 L13.2 12.8 L10 24 Z');
        svg.appendChild(dart);
        label = el('span', 'fc-label', 'FRIDAY');
        cursor.appendChild(glow);
        cursor.appendChild(ring);
        cursor.appendChild(svg);
        cursor.appendChild(label);
        stage.appendChild(cursor);

        if (typeof ResizeObserver === 'function') {
            observer = new ResizeObserver(() => snapToCurrent());
            observer.observe(stage);
        } else {
            window.addEventListener('resize', snapToCurrent);
        }
        return true;
    }

    function targetFor(tab, card, image) {
        if (!stage) return null;
        const s = stage.getBoundingClientRect();
        // Gallery stop: the tip rests inside the lit photograph, never on its
        // caption or credit underneath.
        if (image !== undefined && image !== null && image >= 0 && imagesEl) {
            const pic = imagesEl.querySelectorAll('.briefing-figure img')[image];
            if (pic) {
                const r = pic.getBoundingClientRect();
                return {
                    x: r.right - s.left - SPOT_INSET,
                    y: r.top - s.top + r.height * SPOT_FRACTION,
                };
            }
        }
        const cardEls = cardsEl ? cardsEl.querySelectorAll('.briefing-card') : [];
        const active = cardEls[card];
        if (active) {
            const r = active.getBoundingClientRect();
            return {
                x: r.right - s.left - SPOT_INSET,
                y: r.top - s.top + r.height * SPOT_FRACTION,
            };
        }
        const img = imagesEl ? imagesEl.querySelector('.briefing-figure img') : null;
        if (img) {
            const r = img.getBoundingClientRect();
            return { x: r.right - s.left - SPOT_INSET, y: r.top - s.top + r.height * SPOT_FRACTION };
        }
        return { x: Math.max(24, s.width - 72), y: 18 };
    }

    function apply() {
        if (!cursor) return;
        cursor.style.transform = 'translate3d(' + pos.x.toFixed(1) + 'px,' + pos.y.toFixed(1) + 'px,0)';
    }

    // Re-anchor after resize/DPI change. Idle: snap to the active target.
    // In flight: redirect the flight, never teleport it (a tab switch or image
    // decode can resize the stage while the cursor is still flying).
    function snapToCurrent() {
        if (!panel || !panel.classList.contains('visible')) return;
        const t = targetFor(activeTab, activeCard, activeImage);
        if (!t) return;
        if (move) { move.to = t; return; }
        pos = t;
        apply();
    }

    function animateTo(target) {
        if (!target) return;
        if (rafId) { cancelAnimationFrame(rafId); rafId = 0; }
        if (prefersReducedMotion()) {
            pos = target;
            move = null;
            apply();
            return;
        }
        // Start the clock on the first rAF tick, not in the click handler:
        // the two clocks can differ (and a slow first frame would otherwise
        // teleport the cursor instead of flying it).
        move = { from: { x: pos.x, y: pos.y }, to: target, start: null };
        rafId = requestAnimationFrame(step);
    }

    function step(now) {
        rafId = 0;
        if (!move) return;
        if (move.start === null) move.start = now;
        const t = clamp((now - move.start) / MOVE_MS, 0, 1);
        const q = ease(t);
        if (t < 1) {
            // Flight: one pure Mo.Ease curve to the spot captured at takeoff.
            // Re-aiming mid-flight would bend the curve, and the settle phase
            // below fixes any drift the moving target causes.
            pos = {
                x: move.from.x + (move.to.x - move.from.x) * q,
                y: move.from.y + (move.to.y - move.from.y) * q - ARC_PX * Math.sin(q * Math.PI),
            };
            apply();
            rafId = requestAnimationFrame(step);
            return;
        }
        // Settle: the target keeps moving under the tip - photographs rise as
        // the panel arrives and cards re-arrive after a tab change - so re-aim
        // at its live position until it stops, the way a real pointer would.
        const live = targetFor(activeTab, activeCard, activeImage);
        if (live) move.to = live;
        const err = live ? Math.max(Math.abs(live.x - pos.x), Math.abs(live.y - pos.y)) : 0;
        if (now - move.start < MOVE_MS + 1500) {
            if (live && err > 0.4) {
                pos = { x: pos.x + (live.x - pos.x) * 0.35, y: pos.y + (live.y - pos.y) * 0.35 };
                apply();
            }
            rafId = requestAnimationFrame(step);
            return;
        }
        pos = move.to;
        move = null;
        apply();
    }

    // ---- rendering -------------------------------------------------------

    function renderHead() {
        titleEl.textContent = doc.title || '';
        lineEl.textContent = doc.line || '';
        lineEl.style.display = doc.line ? '' : 'none';
    }

    function renderImages() {
        imagesEl.textContent = '';
        const images = doc.images || [];
        imagesEl.style.display = images.length ? '' : 'none';
        images.forEach((image, index) => {
            const figure = el('figure', 'briefing-figure');
            figure.dataset.index = String(index);
            const img = document.createElement('img');
            img.src = image.src;
            img.alt = image.caption || doc.title || 'Briefing photograph';
            img.decoding = 'async';
            img.draggable = false;
            figure.appendChild(img);
            if (image.caption || image.credit) {
                const cap = el('figcaption', 'briefing-caption');
                cap.appendChild(el('span', 'briefing-caption-text', image.caption || ''));
                if (image.credit) cap.appendChild(el('span', 'briefing-credit', image.credit));
                figure.appendChild(cap);
            }
            imagesEl.appendChild(figure);
        });
    }

    function lightFigure(index) {
        if (!imagesEl) return;
        const figures = imagesEl.querySelectorAll('.briefing-figure');
        figures.forEach((node, i) => {
            const lit = i === index;
            node.classList.toggle('lit', lit);
            if (lit) node.setAttribute('aria-current', 'true');
            else node.removeAttribute('aria-current');
        });
    }

    function renderTabs() {
        tabsEl.textContent = '';
        const tabs = doc.tabs || [];
        tabsEl.style.display = tabs.length > 1 ? '' : 'none';
        tabs.forEach((tab, index) => {
            const btn = el('button', 'briefing-tab', tab.name);
            btn.type = 'button';
            btn.setAttribute('role', 'tab');
            btn.setAttribute('aria-selected', index === activeTab ? 'true' : 'false');
            btn.classList.toggle('active', index === activeTab);
            btn.addEventListener('click', () => {
                goTo(index, 0, true);
            });
            tabsEl.appendChild(btn);
        });
    }

    function renderCards() {
        cardsEl.textContent = '';
        const tab = (doc.tabs || [])[activeTab];
        const cards = tab ? tab.cards || [] : [];
        cards.forEach((card, index) => {
            const node = el('article', 'briefing-card');
            node.dataset.index = String(index);
            // Stagger index for the entrance/tab-change delay (ITACHI
            // GuidePanel.Paint brings cards in .42 + i*.06 after the tabs).
            node.style.setProperty('--i', String(index));
            // Long cards take the full row; short ones pair up (ITACHI Lay()).
            if ((card.text || '').length > 150) node.classList.add('wide');
            if (card.label) node.appendChild(el('div', 'briefing-card-label', card.label));
            if (card.text) node.appendChild(el('div', 'briefing-card-text', card.text));
            cardsEl.appendChild(node);
        });
    }

    function lightCard(index) {
        if (!cardsEl) return;
        const cardEls = cardsEl.querySelectorAll('.briefing-card');
        cardEls.forEach((node, i) => {
            const lit = i === index;
            node.classList.toggle('lit', lit);
            if (lit) node.setAttribute('aria-current', 'true');
            else node.removeAttribute('aria-current');
        });
    }

    function clearTour() {
        if (tourTimer) { clearTimeout(tourTimer); tourTimer = null; }
    }

    function buildSequence() {
        tourSeq = [];
        // The gallery comes first: the cursor walks every photograph before
        // the cards (ITACHI rests its pointer on the pictures too).
        const images = doc.images || [];
        for (let i = 0; i < images.length; i++) tourSeq.push({ image: i });
        (doc.tabs || []).forEach((tab, ti) => {
            (tab.cards || []).forEach((_, ci) => tourSeq.push({ tab: ti, card: ci }));
        });
    }

    function dwellFor(item) {
        if (item && item.image !== undefined && item.image !== null) return 2600;
        const card = (doc.tabs[item.tab] && doc.tabs[item.tab].cards[item.card]) || {};
        const len = (card.label || '').length + (card.text || '').length;
        // 3.0 s floor for a headline card, +22 ms per character of text.
        return clamp(3000 + len * 22, 3000, 7500);
    }

    function scheduleNext() {
        clearTour();
        if (!tourActive || tourSeq.length === 0 || document.hidden) return;
        const item = tourSeq[tourIndex];
        if (!item) return;
        tourTimer = setTimeout(() => {
            tourTimer = null;
            if (!tourActive) return;
            const next = (tourIndex + 1) % tourSeq.length;
            const entry = tourSeq[next];
            if (entry.image !== undefined && entry.image !== null) goTo(-1, -1, false, entry.image);
            else goTo(entry.tab, entry.card, false);
        }, dwellFor(item));
    }

    // goTo(tab, card, manual, image): switches tab if needed, lights the card
    // (or the photograph when `image` is given), moves the cursor there.
    // manual=true restarts the tour from here.
    function goTo(tab, card, manual, image) {
        if (!doc) return;
        if (image !== undefined && image !== null && image >= 0) {
            activeImage = image;
            activeCard = -1;
            const flatImg = tourSeq.findIndex((s) => s.image === image);
            if (flatImg >= 0) tourIndex = flatImg;
            lightCard(-1);
            lightFigure(image);
            if (manual) tourActive = true;
            animateTo(targetFor(activeTab, -1, image));
            if (tourActive) scheduleNext();
            return;
        }
        activeImage = -1;
        lightFigure(-1);
        const tabs = doc.tabs || [];
        const nextTab = clamp(tab, 0, Math.max(0, tabs.length - 1));
        const cards = (tabs[nextTab] && tabs[nextTab].cards) || [];
        const nextCard = cards.length ? clamp(card, 0, cards.length - 1) : -1;
        const tabChanged = nextTab !== activeTab || !cardsEl.children.length;
        const flat = tourSeq.findIndex((s) => s.tab === nextTab && s.card === nextCard);
        if (flat >= 0) tourIndex = flat;
        activeTab = nextTab;
        activeCard = nextCard;
        if (tabChanged) {
            renderTabs();
            renderCards();
        }
        lightCard(activeCard);
        if (manual) tourActive = true;
        // Measure after layout so the destination matches the rendered card.
        const target = targetFor(activeTab, activeCard, -1);
        animateTo(target);
        if (tourActive) scheduleNext();
    }

    function render(briefing) {
        if (!briefing || !Array.isArray(briefing.tabs)) return false;
        if (!ensureDom()) return false;
        clearTour();
        doc = briefing;
        activeTab = 0;
        activeCard = -1;
        activeImage = -1;
        tourIndex = -1;
        buildSequence();
        renderHead();
        renderImages();
        renderTabs();
        renderCards();
        lightCard(-1);
        lightFigure(-1);
        panel.classList.remove('hidden');
        panel.classList.add('visible');
        panel.setAttribute('aria-hidden', 'false');
        // The briefing owns the screen: hide the central reticle/eye so the
        // photographs and cards are the primary visual content.
        document.body.classList.add('briefing-open');
        // Start resting at the first target (a photograph, if there is one).
        const firstEntry = tourSeq[0] || {};
        const first = firstEntry.image !== undefined && firstEntry.image !== null
            ? targetFor(activeTab, -1, firstEntry.image)
            : targetFor(activeTab, -1, -1);
        pos = first || { x: 24, y: 24 };
        apply();
        if (tourSeq.length) {
            tourActive = true;
            // The tour waits for the panel to seat: the rail locks at 280 ms
            // and the glass clears at 560 ms (assets/cues.json), so nothing
            // lights before the box has arrived.
            tourTimer = setTimeout(() => {
                tourTimer = null;
                if (!tourActive || !panel) return;
                if (firstEntry.image !== undefined && firstEntry.image !== null) {
                    goTo(-1, -1, false, firstEntry.image);
                } else {
                    goTo(firstEntry.tab, firstEntry.card, false);
                }
            }, 560);
        } else {
            tourActive = false;
            animateTo(first);
        }
        return true;
    }

    function hide() {
        clearTour();
        if (rafId) { cancelAnimationFrame(rafId); rafId = 0; }
        move = null;
        tourActive = false;
        doc = null;
        document.body.classList.remove('briefing-open');
        if (!panel) return;
        panel.classList.remove('visible');
        // The panel leaves the way it came in: the sheet sweeps back up and
        // the box folds into a rail (320 ms, ITACHI's Panel.Leave). The DOM
        // is torn down after it; a reopen inside that window cancels the
        // teardown through the briefing-exit class token.
        const dying = panel;
        dying.classList.add('briefing-exit');
        dying.setAttribute('aria-hidden', 'true');
        if (observer) { observer.disconnect(); observer = null; }
        panel = null; stage = null; cursor = null; label = null;
        imagesEl = null; tabsEl = null; cardsEl = null;
        titleEl = null; lineEl = null;
        activeTab = 0; activeCard = -1; activeImage = -1;
        tourIndex = -1; tourSeq = [];
        setTimeout(() => {
            if (!dying.classList.contains('briefing-exit')) return;
            dying.classList.remove('briefing-exit');
            dying.classList.add('hidden');
            dying.textContent = '';
        }, 340);
    }

    // Pause the tour while the tab is hidden so timers do not fire in the
    // background; resume the remaining dwell when it comes back.
    document.addEventListener('visibilitychange', () => {
        if (!panel || !panel.classList.contains('visible')) return;
        if (document.hidden) clearTour();
        else if (tourActive) scheduleNext();
    });

    async function demo(topic) {
        try {
            const res = await fetch('/api/briefing/demo?topic=' + encodeURIComponent(topic || 'rtx5080'));
            if (!res.ok) throw new Error('HTTP ' + res.status);
            const data = await res.json();
            if (data && data.briefing) return render(data.briefing);
        } catch (e) {
            if (window.console) console.warn('[briefing] demo failed:', e && e.message);
        }
        return false;
    }

    const BriefingSystem = {
        render,
        hide,
        demo,
        // Point at a specific tab/card (manual control; restarts the tour there).
        point(tab, card) { goTo(tab, card, true); },
        get visible() { return !!(panel && panel.classList.contains('visible')); },
        _debug() { return { pos: { x: pos.x, y: pos.y }, activeTab, activeCard, tourIndex, tourActive, moving: !!move }; },
    };
    window.BriefingSystem = BriefingSystem;
})();
