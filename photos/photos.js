// Photos tab: thumbnails fade in as they arrive, the set numbers in the bar
// follow the scroll, and clicking a photo opens a full-screen viewer with the
// photo's histogram and details in a strip underneath. Without this script
// each photo is a plain link to its JPEG.
(() => {
    const links = [...document.querySelectorAll('.photo')];
    if (!links.length) return;
    const ratio = (a) => a.dataset.w / a.dataset.h;

    // A thumbnail still on its way starts hidden, showing the photo's average
    // colour, and fades in once it has loaded.
    for (const a of links) {
        const img = a.querySelector('img');
        if (img.complete) continue;
        img.classList.add('pending');
        const arrived = () => img.classList.remove('pending');
        img.addEventListener('load', arrived, { once: true });
        img.addEventListener('error', arrived, { once: true });
    }

    // The set numbers at the end of the tab bar follow the scroll: the one
    // for the set now under the bar is filled in.
    const bar = document.querySelector('.tabs');
    const sets = [...document.querySelectorAll('.set')];
    const numbers = [...bar.querySelectorAll('.pages a')];
    let inView = -1;

    function follow() {
        const line = bar.getBoundingClientRect().bottom + 8;
        let at = 0;
        sets.forEach((set, i) => { if (set.getBoundingClientRect().top <= line) at = i; });
        // The last set may be too short to ever reach the bar.
        if (innerHeight + scrollY >= document.documentElement.scrollHeight - 2) at = sets.length - 1;
        if (at === inView) return;
        inView = at;
        numbers.forEach((a, i) => {
            if (i === at) a.setAttribute('aria-current', 'true');
            else a.removeAttribute('aria-current');
        });
    }

    if (numbers.length) {
        addEventListener('scroll', follow, { passive: true });
        addEventListener('resize', follow);
        follow();
    }

    if (typeof HTMLDialogElement !== 'function') return;

    // The viewer: the photo, and under it a strip holding its histogram and
    // two rows of labelled details.
    const viewer = document.createElement('dialog');
    viewer.className = 'viewer';
    viewer.tabIndex = -1;
    viewer.setAttribute('aria-label', 'Photo viewer');
    viewer.innerHTML = `
        <div class="viewer-frame">
            <div class="viewer-stage"></div>
            <div class="viewer-strip">
                <dl class="viewer-data">
                    <div class="viewer-hist" role="img" aria-label="Brightness histogram">
                        <svg viewBox="0 0 64 100" preserveAspectRatio="none" aria-hidden="true"><path/></svg>
                    </div>
                </dl>
            </div>
        </div>
        <p class="viewer-count"></p>
        <button type="button" class="viewer-close" aria-label="Close">&times;</button>
        <button type="button" class="viewer-prev" aria-label="Previous photo">&#8249;</button>
        <button type="button" class="viewer-next" aria-label="Next photo">&#8250;</button>`;
    document.body.append(viewer);

    const part = (name) => viewer.querySelector('.viewer-' + name);
    const frame = part('frame');
    const stage = part('stage');
    const strip = part('strip');
    const data = part('data');
    const hist = part('hist');
    let current = -1;

    // Largest width on file, read off the end of a srcset ("... 2400w").
    const maxWidth = (a) => parseInt(a.dataset.avif.split(' ').pop(), 10);

    // The room for a photo: the window's width, and the height above the strip.
    function room() {
        const style = getComputedStyle(viewer);
        return {
            x: viewer.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight),
            y: viewer.clientHeight - parseFloat(style.paddingTop) - parseFloat(style.paddingBottom)
                - parseFloat(getComputedStyle(frame).rowGap) - strip.offsetHeight,
        };
    }

    // The width a photo can be drawn at: within that room, and no larger than the file.
    function fit(a) {
        const { x, y } = room();
        return Math.max(1, Math.floor(Math.min(x, y * ratio(a), maxWidth(a))));
    }

    // The strip stays put from photo to photo: pinned to the bottom, and as
    // wide as an ordinary 3:2 landscape photo fills the window, so it shares
    // that photo's edges. Other shapes are centred above it. On a narrow
    // screen the strip's width changes its height, and so the room above it,
    // so settle the two over a few passes.
    function layout() {
        const a = links[current];
        let width = 0;
        for (let pass = 0; pass < 3; pass++) {
            const { x, y } = room();
            frame.style.setProperty('--strip', Math.floor(Math.min(x, y * 1.5)) + 'px');
            width = fit(a);
            frame.style.setProperty('--w', width + 'px');
            frame.style.setProperty('--h', Math.round(width / ratio(a)) + 'px');
        }
        return width;
    }

    function picture(a, width) {
        const sizes = width + 'px';
        const source = document.createElement('source');
        source.type = 'image/avif';
        source.sizes = sizes;
        source.srcset = a.dataset.avif;

        const thumb = a.querySelector('img');
        const img = document.createElement('img');
        img.className = 'viewer-img';
        img.alt = thumb.alt;
        if (thumb.currentSrc) img.style.backgroundImage = `url("${thumb.currentSrc}")`;
        img.sizes = sizes;
        img.srcset = a.dataset.jpg;
        img.src = a.href;

        const pic = document.createElement('picture');
        pic.append(source, img);
        return pic;
    }

    // One labelled value in the strip. A value the file doesn't have shows as a dash.
    function detail(label, value, extra) {
        const cell = document.createElement('div');
        const dt = document.createElement('dt');
        const dd = document.createElement('dd');
        dt.textContent = label;
        dd.textContent = value || '–';
        if (!value) dd.className = 'none';
        if (value && extra) {
            const small = document.createElement('span');
            small.textContent = extra;
            dd.append(' ', small);
        }
        cell.append(dt, dd);
        return cell;
    }

    // Fetch a neighbour ahead of time, in whichever format this browser is using.
    function preload(i) {
        const a = links[i];
        if (!a) return;
        const avif = /\.avif(\?|$)/.test(links[current].querySelector('img').currentSrc);
        const img = new Image();
        img.sizes = fit(a) + 'px';
        img.srcset = avif ? a.dataset.avif : a.dataset.jpg;
    }

    function show(i) {
        if (i < 0 || i >= links.length) return;
        current = i;
        const a = links[i];
        const d = a.dataset;
        if (!viewer.open) {
            viewer.showModal();
            viewer.focus(); // on the viewer itself, so no button is left looking selected
            document.documentElement.style.overflow = 'hidden';
        }

        // The histogram: one step per value, black on the left to white on the right.
        hist.querySelector('path').setAttribute('d',
            'M0 100' + d.hist.split(',').map((v, x) => `V${100 - v}H${x + 1}`).join('') + 'V100Z');
        // Top row is the exposure, bottom row is what, where and when.
        data.replaceChildren(hist,
            detail('Shutter', d.shutter), detail('Aperture', d.aperture),
            detail('ISO', d.iso), detail('Focal', d.focal),
            detail('Camera', d.camera), detail('Lens', d.lens),
            detail('Place', d.place), detail('Date', d.date, d.time));
        part('count').textContent = `${i + 1} / ${links.length}`;
        part('prev').hidden = i === 0;
        part('next').hidden = i === links.length - 1;

        stage.replaceChildren(picture(a, layout()));
        history.replaceState(null, '', '#' + a.id);
        preload(i + 1);
        preload(i - 1);
    }

    links.forEach((a, i) => a.addEventListener('click', (e) => {
        if (e.button || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
        e.preventDefault();
        show(i);
    }));

    part('close').addEventListener('click', () => viewer.close());
    part('prev').addEventListener('click', () => show(current - 1));
    part('next').addEventListener('click', () => show(current + 1));

    // A click on the empty space around the photo closes the viewer.
    viewer.addEventListener('click', (e) => {
        if (e.target === viewer || e.target === frame || e.target === stage) viewer.close();
    });

    // Listened for on the whole page, so the arrows work wherever the keyboard's focus is.
    document.addEventListener('keydown', (e) => {
        if (!viewer.open) return;
        if (e.key === 'ArrowRight') show(current + 1);
        else if (e.key === 'ArrowLeft') show(current - 1);
    });

    // Swipe sideways for the next or previous photo. Not while the page is
    // pinch-zoomed: there a one-finger drag is the reader looking around.
    const zoomedIn = () => !!window.visualViewport && window.visualViewport.scale > 1.01;
    let touch = null;
    viewer.addEventListener('touchstart', (e) => {
        touch = e.touches.length === 1 && !zoomedIn() ? e.touches[0] : null;
    }, { passive: true });
    viewer.addEventListener('touchend', (e) => {
        if (!touch || zoomedIn()) {
            touch = null;
            return;
        }
        const dx = e.changedTouches[0].clientX - touch.clientX;
        const dy = e.changedTouches[0].clientY - touch.clientY;
        touch = null;
        if (Math.abs(dx) > 40 && Math.abs(dx) > Math.abs(dy) * 1.5) show(current + (dx < 0 ? 1 : -1));
    });

    // The photo stays in place while the viewer fades out; the page behind is
    // left at the photo that was open.
    viewer.addEventListener('close', () => {
        document.documentElement.style.overflow = '';
        history.replaceState(null, '', location.pathname + location.search);
        links[current].focus({ preventScroll: true });
        links[current].scrollIntoView({ block: 'nearest' });
    });

    // Refit when the window changes, and keep the photo sharp if it grew.
    addEventListener('resize', () => {
        if (!viewer.open) return;
        const sizes = layout() + 'px';
        stage.querySelectorAll('source, img').forEach((el) => { el.sizes = sizes; });
    });

    // A link to /photos/#some-photo opens straight to it.
    function openLinked() {
        const linked = links.findIndex((a) => '#' + a.id === location.hash);
        if (linked >= 0 && (linked !== current || !viewer.open)) show(linked);
    }
    addEventListener('hashchange', openLinked);
    openLinked();
})();
