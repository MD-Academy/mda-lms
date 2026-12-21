// Shared Apple-Pencil drawing engine — used by the PDF overlay in viewer.html
// and by the standalone notebook.html. No external library: strokes are plain
// JSON (normalized 0-1 coordinates, so they replay correctly at any zoom/
// screen size later) and rendering is a small hand-rolled canvas routine.
//
// pointerType 'pen' (Apple Pencil) and 'mouse' (a laptop/desktop teacher with
// no stylus) both draw or erase. Only 'touch' (a finger) is ignored, so a
// finger can keep scrolling the page normally on tablets/phones — the caller
// still needs `touch-action: pan-y` (scrollable pages) or `touch-action: none`
// (single-page views) on the canvas's CSS for the browser's own gesture
// recognizer to agree.

function createInk(canvas, opts) {
    opts = opts || {};
    const ctx = canvas.getContext('2d');

    let tool = opts.tool || 'pen';
    let color = opts.color || '#e11d48';
    let widthFrac = opts.widthFrac || 0.004;
    let enabled = opts.enabled !== false;

    let strokes = [];           // [{color, width, points:[{x,y,p}]}]
    let undoStack = [];         // [{type:'add'|'erase'|'clear', ...}]
    let activePointerId = null;
    let liveStroke = null;      // the stroke currently being drawn, or null
    let eraseBatch = null;      // [{stroke, index}] erased during the current drag
    const dirtyCbs = [];

    function toPx(pt) { return { x: pt.x * canvas.width, y: pt.y * canvas.height }; }

    function strokePath(points, lineWidthPx) {
        if (!points.length) return;
        ctx.lineCap = 'round'; ctx.lineJoin = 'round'; ctx.lineWidth = lineWidthPx;
        if (points.length === 1) {
            const p = toPx(points[0]);
            ctx.beginPath(); ctx.arc(p.x, p.y, lineWidthPx / 2, 0, Math.PI * 2); ctx.fillStyle = ctx.strokeStyle; ctx.fill();
            return;
        }
        ctx.beginPath();
        let prev = toPx(points[0]);
        ctx.moveTo(prev.x, prev.y);
        for (let i = 1; i < points.length - 1; i++) {
            const cur = toPx(points[i]);
            const next = toPx(points[i + 1]);
            const mx = (cur.x + next.x) / 2, my = (cur.y + next.y) / 2;
            ctx.quadraticCurveTo(cur.x, cur.y, mx, my);
        }
        const last = toPx(points[points.length - 1]);
        ctx.lineTo(last.x, last.y);
        ctx.stroke();
    }

    function redraw() {
        ctx.clearRect(0, 0, canvas.width, canvas.height);
        for (const s of strokes) {
            ctx.strokeStyle = s.color;
            strokePath(s.points, s.width * canvas.width);
        }
    }

    function fireDirty() { dirtyCbs.forEach(cb => { try { cb(); } catch (e) { console.warn('[ink] onDirty handler failed:', e); } }); }

    function pointFromEvent(e) {
        const rect = canvas.getBoundingClientRect();
        return {
            x: (e.clientX - rect.left) / rect.width,
            y: (e.clientY - rect.top) / rect.height,
            p: e.pressure || 0.5
        };
    }

    function eraseAt(pt) {
        const px = toPx(pt);
        const threshPx = 0.025 * canvas.width;
        for (let i = strokes.length - 1; i >= 0; i--) {
            const s = strokes[i];
            for (const sp of s.points) {
                const spx = toPx(sp);
                if (Math.hypot(spx.x - px.x, spx.y - px.y) < threshPx) {
                    const [removed] = strokes.splice(i, 1);
                    eraseBatch.push({ stroke: removed, index: i });
                    redraw();
                    return;
                }
            }
        }
    }

    function onPointerDown(e) {
        if (!enabled || e.pointerType === 'touch') return;
        e.preventDefault();
        activePointerId = e.pointerId;
        try { canvas.setPointerCapture(e.pointerId); } catch (err) {}
        if (tool === 'eraser') {
            eraseBatch = [];
            eraseAt(pointFromEvent(e));
        } else {
            liveStroke = { color, width: widthFrac, points: [pointFromEvent(e)] };
        }
    }
    function onPointerMove(e) {
        if (e.pointerId !== activePointerId) return;
        e.preventDefault();
        if (tool === 'eraser') {
            if (eraseBatch) eraseAt(pointFromEvent(e));
            return;
        }
        if (!liveStroke) return;
        liveStroke.points.push(pointFromEvent(e));
        // Incremental draw of just the newest segment for responsiveness; the
        // committed stroke gets one smoothed full redraw on pointerup.
        ctx.strokeStyle = liveStroke.color;
        const pts = liveStroke.points;
        strokePath(pts.slice(Math.max(0, pts.length - 3)), liveStroke.width * canvas.width);
    }
    function finishStroke() {
        if (tool === 'eraser') {
            if (eraseBatch && eraseBatch.length) {
                undoStack.push({ type: 'erase', items: eraseBatch });
                fireDirty();
            }
            eraseBatch = null;
        } else if (liveStroke) {
            if (liveStroke.points.length) {
                strokes.push(liveStroke);
                undoStack.push({ type: 'add', stroke: liveStroke });
                // Paint just the finished stroke on top of what's already there —
                // NOT a full redraw(). Clearing + re-rendering every past stroke on
                // every single stroke completion is O(total strokes so far) each
                // time, so a page of real handwriting (many short strokes) gets
                // slower with every line, stalling input between strokes. A plain
                // underline (one long stroke) never showed it.
                ctx.strokeStyle = liveStroke.color;
                strokePath(liveStroke.points, liveStroke.width * canvas.width);
                fireDirty();
            }
            liveStroke = null;
        }
        activePointerId = null;
    }
    function onPointerUp(e) { if (e.pointerId === activePointerId) finishStroke(); }
    function onPointerCancel(e) { if (e.pointerId === activePointerId) finishStroke(); }

    // iOS starts its own long-press gesture recognizer (text-selection loupe /
    // Lookup) straight off the underlying touch, independent of pointer events
    // and not fully silenced by -webkit-user-select/-webkit-touch-callout alone.
    // Every new stroke's touch-down briefly pauses before moving (same as
    // starting any letter), which is enough to trigger it and stalls ~1s before
    // the page hands the touch back to us — only while this layer is actually
    // armed for drawing, so it never swallows normal finger scrolling.
    function onTouchStart(e) { if (enabled) e.preventDefault(); }
    function onTouchMove(e) { if (enabled) e.preventDefault(); }

    canvas.addEventListener('pointerdown', onPointerDown);
    canvas.addEventListener('pointermove', onPointerMove);
    canvas.addEventListener('pointerup', onPointerUp);
    canvas.addEventListener('pointercancel', onPointerCancel);
    canvas.addEventListener('touchstart', onTouchStart, { passive: false });
    canvas.addEventListener('touchmove', onTouchMove, { passive: false });

    return {
        setStrokes(arr) { strokes = Array.isArray(arr) ? arr.map(s => ({ color: s.color, width: s.width, points: s.points || [] })) : []; undoStack = []; redraw(); },
        getStrokes() { return strokes.map(s => ({ color: s.color, width: s.width, points: s.points })); },
        setTool(t) { tool = t === 'eraser' ? 'eraser' : 'pen'; },
        setEnabled(v) { enabled = !!v; },
        setColor(hex) { color = hex; },
        setWidthFrac(frac) { widthFrac = frac; },
        undo() {
            const action = undoStack.pop();
            if (!action) return;
            if (action.type === 'add') {
                const idx = strokes.indexOf(action.stroke);
                if (idx !== -1) strokes.splice(idx, 1);
            } else if (action.type === 'erase') {
                // Reinsert in ascending index order so positions line up.
                action.items.slice().sort((a, b) => a.index - b.index).forEach(it => strokes.splice(it.index, 0, it.stroke));
            } else if (action.type === 'clear') {
                strokes = action.removed;
            }
            redraw();
            fireDirty();
        },
        clear() {
            if (!strokes.length) return;
            undoStack.push({ type: 'clear', removed: strokes });
            strokes = [];
            redraw();
            fireDirty();
        },
        onDirty(cb) { dirtyCbs.push(cb); },
        destroy() {
            canvas.removeEventListener('pointerdown', onPointerDown);
            canvas.removeEventListener('pointermove', onPointerMove);
            canvas.removeEventListener('pointerup', onPointerUp);
            canvas.removeEventListener('pointercancel', onPointerCancel);
            canvas.removeEventListener('touchstart', onTouchStart);
            canvas.removeEventListener('touchmove', onTouchMove);
        }
    };
}
