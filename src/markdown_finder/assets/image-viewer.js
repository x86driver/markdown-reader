// Installed by the reader in WebEngine's isolated application world.
// Document strings are assigned to DOM properties, never used as markup.
(() => {
    const images = document.querySelectorAll('main img');
    if (!images.length) return;

    // The application's fixed light palette can differ from the desktop.
    // Fall back to Chromium's media query if Qt has no platform preference.
    const systemDark = matchMedia('(prefers-color-scheme: dark)');
    let preference;
    window.setImageScheme = scheme => {
        preference = scheme;
        const active = scheme || (systemDark.matches ? 'dark' : 'light');
        for (const source of document.querySelectorAll('picture source[media]')) {
            source.dataset.query ||= source.media;
            source.media = source.dataset.query.includes(active) ? 'all' : 'not all';
        }
    };
    systemDark.addEventListener('change', () => window.setImageScheme(preference));
    for (const image of document.querySelectorAll('picture img')) {
        const sources = image.parentNode.querySelectorAll('source');
        function update() {
            const selected = [...sources].find(s => s.isConnected && new URL(s.srcset, document.baseURI).href === image.currentSrc);
            if (selected && image.complete && !image.naturalWidth) {
                // A missing variant must not hide a working fallback.
                selected.remove();
                return;
            }
            image.classList.toggle('dark-image', (selected?.dataset.query || selected?.media || '').includes('dark'));
        }
        image.addEventListener('load', update);
        image.addEventListener('error', update);
        update();
    }

    function preview(original, url) {
        const dialog = document.createElement('dialog');
        dialog.className = 'image-viewer';
        dialog.setAttribute('aria-label', '圖片預覽');
        dialog.innerHTML = `
            <div class="image-tools">
                <span></span>
                <button aria-label="縮小" title="縮小">−</button>
                <button aria-label="放大" title="放大">＋</button>
                <button>符合視窗</button>
                <button autofocus title="關閉 (Esc)">關閉</button>
            </div>
            <div class="image-stage" tabindex="0"><img draggable="false"></div>`;
        const stage = dialog.querySelector('.image-stage');
        const image = stage.querySelector('img');
        const label = dialog.querySelector('span');
        const [minus, plus, fit, close] = dialog.querySelectorAll('button');
        image.alt = label.textContent = original.alt || '圖片預覽';
        let scale = 1;

        // Keep the point under the mouse (or the centre for buttons) fixed.
        function zoom(value, x = stage.clientWidth / 2, y = stage.clientHeight / 2) {
            if (!image.naturalWidth) return;
            const previous = image.getBoundingClientRect();
            const bounds = stage.getBoundingClientRect();
            const fx = previous.width ? (bounds.left + x - previous.left) / previous.width : 0.5;
            const fy = previous.height ? (bounds.top + y - previous.top) / previous.height : 0.5;
            scale = Math.min(12, Math.max(1, value));
            const width = Math.min(stage.clientWidth, stage.clientHeight * image.naturalWidth / image.naturalHeight);
            image.style.width = width * scale + 'px';
            stage.scrollLeft = fx * image.width - x;
            stage.scrollTop = fy * image.height - y;
            minus.disabled = fit.disabled = scale === 1;
            plus.disabled = scale === 12;
        }
        minus.onclick = () => zoom(scale / 1.5);
        plus.onclick = () => zoom(scale * 1.5);
        fit.onclick = () => zoom(1);
        close.onclick = () => dialog.close();
        stage.onwheel = event => {
            event.preventDefault();
            const bounds = stage.getBoundingClientRect();
            zoom(scale * Math.exp(-event.deltaY * 0.002),
                 event.clientX - bounds.left, event.clientY - bounds.top);
        };
        stage.onpointerdown = event => {
            if (event.button !== 0) return;
            stage.setPointerCapture(event.pointerId);
            const x = stage.scrollLeft + event.clientX;
            const y = stage.scrollTop + event.clientY;
            stage.onpointermove = move => stage.scrollTo(x - move.clientX, y - move.clientY);
        };
        stage.onlostpointercapture = () => stage.onpointermove = null;
        image.onload = () => zoom(scale);
        image.onerror = () => {
            if (image.src !== original.currentSrc && original.naturalWidth)
                image.src = original.currentSrc;
            else label.textContent = '無法載入圖片';
        };
        const resize = () => zoom(scale);
        const refresh = () => {
            stage.classList.toggle('dark-image', original.classList.contains('dark-image'));
            image.src = original.currentSrc;
        };
        if (!url) original.addEventListener('load', refresh);
        window.addEventListener('resize', resize);
        dialog.onclose = () => {
            original.removeEventListener('load', refresh);
            window.removeEventListener('resize', resize);
            dialog.remove();
        };
        document.body.append(dialog);
        dialog.showModal();
        if (url) image.src = url;
        else refresh();
    }

    for (const image of images) {
        const link = image.closest('a');
        // Keep ordinary Markdown links, including linked badges, navigable.
        if (link && (link.protocol !== 'file:' ||
            !/\.(avif|bmp|gif|ico|jpe?g|png|svg|webp)$/i.test(link.pathname))) continue;
        if (!image.src.startsWith('file:')) continue;
        const target = link || image;
        if (!link) {
            target.tabIndex = 0;
            target.setAttribute('role', 'button');
            target.onkeydown = event => {
                if (event.key === 'Enter' || event.key === ' ') {
                    event.preventDefault();
                    target.click();
                }
            };
        }
        target.classList.add('zoomable-image');
        target.setAttribute('aria-haspopup', 'dialog');
        target.addEventListener('click', event => {
            event.preventDefault();
            // A picture linked to its fallback should enlarge the active variant.
            preview(image, link && link.href !== image.src ? link.href : null);
        });
    }
})();
