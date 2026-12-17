/**
 * sld_controller.js — Single-Line Diagram rendering engine (v4).
 *
 * Professional PowerFactory / ETAP style with:
 *   - DOWN direction (HV at top, LV at bottom)
 *   - Thick-line bus bars with end caps
 *   - Smart edge-to-bus face snapping (geometric, not hardcoded)
 *   - Rounded orthogonal edge corners
 *   - Solid node-group backgrounds with subtle shadows
 *   - Infinite dot-grid canvas (never floats)
 *
 * Two-pass rendering:
 *   1. ELK positions **buses** (flat graph, buses = nodes, lines = edges).
 *   2. JS manually draws equipment rows below each bus bar with vertical
 *      stubs — classic PowerFactory / ETAP style.
 *
 * Input JSON from Python:
 *   {
 *     "elkGraph":      { ... flat ELK graph ... },
 *     "busEquipment":  { "bus_0": [ {equipment}, ... ], ... },
 *     "nodeGroups":    [ { nodeId, name, busIds }, ... ],
 *     "constants":     { busH, stubLen, equipSize, equipSpacing }
 *   }
 */

// ══════════════════════════════════════════════════════════════════
// Global state
// ══════════════════════════════════════════════════════════════════

var sldBridge = null;
var svg = null;
var rootGroup = null;
var elk = null;
var currentData = null;
var currentLayouted = null;
var selectedKey = null;
var labelsVisible = true;
var _pendingLabels = [];       // edge labels drawn in a final pass (avoid all)
var zoomBehavior = null;
var diagramBounds = null;     // { x, y, w, h } after layout
var _minimapBox = null;       // { ox, oy, ms, mmW, mmH } of the navigation minimap
var currentOpsData = null;    // latest operational snapshot (parsed JSON)
var _legendBounds = null;     // { x, y, w, h } of last drawn legend

// Element registry: "type:id" → { group, props }
var elementRegistry = {};
// Bus layout cache: bus_id → { x, y, w, h, color, ... }
var busLayout = {};

// Theme — professional palette
var T = {
    bg:             '#FFFFFF',
    groupBg:        '#F0F3F7',
    groupBorder:    '#C5CFD8',
    groupTitle:     '#4A5568',
    stubLine:       '#8B95A0',
    edgeLine:       '#6B7B8D',
    selGlow:        '#2563EB',
    labelText:      '#4A5568',
    gridDot:        '#E2E6EA',
    edgeLabelBg:    '#FFFFFF',
};


// ══════════════════════════════════════════════════════════════════
// Init
// ══════════════════════════════════════════════════════════════════

var _resizeTimer = null;
var _sldPageReady = false;  // true once QWebChannel is connected

function initSld() {
    console.log('SLD: initSld v5 — optimized rendering');
    svg = d3.select('#sld-container')
        .append('svg')
        .attr('width', '100%')
        .attr('height', '100%')
        .style('opacity', '0');  // Hidden until first layoutAndRender + fitView

    rootGroup = svg.append('g').attr('class', 'sld-root');

    // Zoom — extents are updated dynamically after each layout
    zoomBehavior = d3.zoom()
        .scaleExtent([0.1, 5])
        .on('zoom', function(event) {
            rootGroup.attr('transform', event.transform);
            _updateMinimapViewport();
            _scheduleViewUpdate(false);
        })
        .on('end', function() { _scheduleViewUpdate(true); });
    svg.call(zoomBehavior);
    // Double-click opens the substation under the pointer (zooms elsewhere).
    svg.on('dblclick.zoom', null).on('dblclick', _onDoubleClick);
    document.addEventListener('keydown', function(event) {
        // Escape ends a move or a half-made link first, then a toolbar
        // mode, then the substation.
        if (event.key === 'Escape' && _ctxTarget) { _hideCtxMenu(); return; }
        if (event.key === 'Escape' && _moving) { _endMove(); return; }
        if (event.key === 'Escape' && _linking) { _endLink(); return; }
        if (event.key === 'Escape' && _editMode !== 'select') {
            if (sldBridge) sldBridge.on_mode_reset();
            return;
        }
        if (_site && (event.key === 'Escape' || event.key === 'Backspace')) {
            event.preventDefault();
            closeSite();
        }
    });
    document.getElementById('sld-bc-system').addEventListener('click', closeSite);
    _initCtxMenu();

    svg.on('click', function(event) {
        if (event.target === svg.node() || event.target.tagName === 'svg') {
            if (_moving) _endMove();
            else if (_onBackgroundEditClick(event)) return;
            clearSelection();
            if (sldBridge) sldBridge.on_element_deselected();
        }
    });

    elk = new ELK();

    // Debounced ResizeObserver — avoid rapid redraws during panel resize
    new ResizeObserver(function() {
        if (!diagramBounds || !svg) return;
        if (_resizeTimer) clearTimeout(_resizeTimer);
        _resizeTimer = setTimeout(function() {
            _resizeTimer = null;
            var cw = svg.node().clientWidth;
            var ch = svg.node().clientHeight;
            if (!cw || !ch || cw < 10 || ch < 10) return;  // container not visible yet
            var sc = Math.min(cw / diagramBounds.w, ch / diagramBounds.h);
            zoomBehavior.scaleExtent([Math.max(0.001, sc), 5]);
            // Reposition legend to new upper-right corner
            if (currentData) _drawLegend(currentData);
            // Reposition the navigation minimap to the new bottom-left corner
            _drawMinimap();
            // Reposition frequency gauge below legend
            if (currentOpsData) _drawFrequencyGauge(null, currentOpsData);
        }, 100);
    }).observe(document.getElementById('sld-container'));

    if (typeof QWebChannel !== 'undefined') {
        new QWebChannel(qt.webChannelTransport, function(channel) {
            sldBridge = channel.objects.sldBridge;
            _sldPageReady = true;
            sldBridge.on_sld_ready();
        });
    }
}


// ══════════════════════════════════════════════════════════════════
// Main API
// ══════════════════════════════════════════════════════════════════

function layoutAndRender(jsonStr) {
    var data;
    try { data = JSON.parse(jsonStr); } catch(e) {
        console.error('SLD: bad JSON', e); _showEmpty(true); return;
    }
    currentData = data;
    var elkGraph = data.elkGraph;
    if (!elkGraph || !elkGraph.children || elkGraph.children.length === 0) {
        _showEmpty(true); return;
    }
    _showEmpty(false);

    // Hide diagram + show spinner while ELK computes layout
    _setDiagramVisible(false);
    _showLoading(true);

    // Use setTimeout(0) to yield to browser so spinner paints before
    // synchronous layout / render runs on the JS thread.
    setTimeout(function() {
        if (elkGraph.precomputedLayout) {
            // Python already assigned x/y/sections — skip the layout
            // step entirely. This is the PowerFactory-style grid layout
            // which is O(n) and finishes before the spinner even paints.
            currentLayouted = elkGraph;
            _renderActive();            // stays in an open substation if it still exists
            _showLoading(false);
            _ensureFitView(function() {
                _setDiagramVisible(true);
                if (sldBridge) sldBridge.on_sld_ready();
            });
            return;
        }
        elk.layout(elkGraph).then(function(layouted) {
            currentLayouted = layouted;
            _renderActive();
            _showLoading(false);
            // Wait for valid container dimensions, apply fitView, then reveal
            _ensureFitView(function() {
                _setDiagramVisible(true);
                if (sldBridge) sldBridge.on_sld_ready();
            });
        }).catch(function(err) {
            console.error('SLD: ELK error', err);
            _showLoading(false);
            _setDiagramVisible(true);
        });
    }, 0);
}

/** Show or hide the SVG diagram layer. */
function _setDiagramVisible(visible) {
    if (!svg) return;
    svg.style('opacity', visible ? '1' : '0')
       .style('pointer-events', visible ? 'all' : 'none');
}

/**
 * Ensure fitView runs with valid container dimensions.
 * Retries up to 20 frames (~330ms at 60fps) if the container still
 * has zero size (Qt WebEngine hasn't painted yet).
 */
function _ensureFitView(callback, attempt) {
    attempt = attempt || 0;
    var cw = svg.node().clientWidth;
    var ch = svg.node().clientHeight;
    if ((!cw || !ch || cw < 10 || ch < 10) && attempt < 20) {
        console.log('SLD: _ensureFitView waiting, attempt=' + attempt +
                    ' cw=' + cw + ' ch=' + ch);
        requestAnimationFrame(function() { _ensureFitView(callback, attempt + 1); });
        return;
    }
    console.log('SLD: fitView ready, cw=' + cw + ' ch=' + ch +
                ' bounds=' + JSON.stringify(diagramBounds));
    fitView(false);
    if (callback) callback();
}


// ══════════════════════════════════════════════════════════════════
// Rendering (two-pass)
// ══════════════════════════════════════════════════════════════════

function render(data, layouted) {
    // Draw and measure with every element shown; the view state (level of
    // detail, culling, name overlay) is re-applied at the end.
    _resetViewState();
    _frames = [];
    _cullLayers = {};
    rootGroup.selectAll('*').remove();
    elementRegistry = {};
    busLayout = {};
    selectedKey = null;
    _obstacleGrid = {};  // Reset spatial grid for label collision avoidance
    _pendingLabels = []; // Edge labels are placed last, avoiding every element
    _darkenCache = {};   // Reset color cache

    var C = data.constants || {};
    var busH    = C.busH || 6;
    var stubLen = C.stubLen || 40;
    var eqSize  = C.equipSize || 36;
    var eqSpace = C.equipSpacing || 72;
    var busEquip = data.busEquipment || {};

    // Layer groups (draw order: grid → groups bg → edges → buses → stubs → equipment)
    var gGrid   = rootGroup.append('g').attr('class', 'layer-grid');
    var gGroups = rootGroup.append('g').attr('class', 'layer-groups');
    var gEdges  = rootGroup.append('g').attr('class', 'layer-edges');
    var gBuses  = rootGroup.append('g').attr('class', 'layer-buses');
    var gStubs  = rootGroup.append('g').attr('class', 'layer-stubs');
    var gEquip  = rootGroup.append('g').attr('class', 'layer-equip');

    // ── Pass 1: Collect bus positions from ELK layout ──
    if (layouted.children) {
        layouted.children.forEach(function(busNode) {
            var bid = busNode.id;
            var props = busNode.properties || {};
            var equips = busEquip[bid] || [];
            // Honor orientation from Python (90 = vertical bar). When
            // vertical, barLen runs along the rectangle's height; when
            // horizontal, along its width.
            var pyOrient = (props.orientation === 90) ? 90 : 0;
            var elkW = busNode.width || 200;
            var elkH = busNode.height || busH;
            busLayout[bid] = {
                x: busNode.x || 0,
                y: busNode.y || 0,
                w: elkW,
                h: busH,
                elkW: elkW,
                elkH: elkH,
                color: props.color || T.edgeLine,
                voltageKv: props.voltageKv || 0,
                currentType: props.currentType || 'AC',
                label: props.label || bid,
                elementId: props.elementId || bid,
                junction: !!props.junction,
                equipCenter: props.equipCenter,
                parentNode: props.parentNode,
                equips: equips,
                orientation: pyOrient,
                barLen: pyOrient === 90 ? elkH : elkW,
            };
        });
    }

    // ── Compute bus orientations from edge topology ──
    _computeBusOrientations(layouted, busH, eqSpace);

    // ── Fix edge endpoints: snap to visible bus bar face ──
    // When the layout is precomputed, edges already carry their final
    // start/end/bendPoints — skip the JS-side rebuild entirely. The
    // re-routing was overwriting Python's Z-shape with a midY-collapsed
    // version that piled up edges on the same horizontal line.
    if (!(currentData && currentData.elkGraph
          && currentData.elkGraph.precomputedLayout)) {
        _fixEdgeEndpoints(layouted, busH);
    }

    _frameEdges = layouted.edges || [];

    // ── Open substation: lines to other substations end in short stubs ──
    if (data.siteView && layouted.edges) {
        _cutStubs(layouted.edges, (data.nodeGroups || [])[0], busH, stubLen, eqSize);
    }

    // ── Draw node group backgrounds ──
    var nodeGroups = data.nodeGroups || [];
    nodeGroups.forEach(function(ng) {
        _drawNodeGroup(gGroups, ng, busH, stubLen, eqSize, eqSpace);
    });

    // ── Bars and their labels are obstacles before any edge is drawn, so the
    //    transformer windings and edge labels placed below keep off them. ──
    Object.keys(busLayout).forEach(function(bid) {
        _addBusObstacle(busLayout[bid], busH);
    });

    // ── Draw inter-bus edges ──
    if (layouted.edges) {
        layouted.edges.forEach(function(edge) {
            _drawEdge(gEdges, edge, busH);
        });
    }

    // ── Draw buses + stubs + equipment ──
    Object.keys(busLayout).forEach(function(bid) {
        _drawBus(gBuses, gStubs, gEquip, bid, busH, stubLen, eqSize, eqSpace);
    });

    // ── Final pass: place edge labels now that EVERY element (bars, edges,
    //    equipment) is a registered obstacle, so labels avoid them all while
    //    still sitting on their own line. ──
    _pendingLabels.forEach(_drawPendingLabel);

    // ── Compute diagram bounds & draw grid ──
    _updateDiagramBounds(gGrid);
    // Note: fitView is called by _ensureFitView in layoutAndRender,
    // AFTER render completes and container dimensions are verified.

    // ── Fixed legend overlay (outside rootGroup — not affected by zoom) ──
    _drawLegend(data);

    // ── Navigation minimap (bottom-left, fixed) for large systems ──
    _drawMinimap();

    // ── Level of detail, culling index, substation names ──
    _frames.sort(function(a, b) { return b.prio - a.prio; });
    _buildCullIndex();
    _scheduleViewUpdate(true);
    _markTargets();
}


// ══════════════════════════════════════════════════════════════════
// Bus orientation — auto-detect from edge topology
// ══════════════════════════════════════════════════════════════════

/**
 * Determine whether each bus should be horizontal (0°) or vertical (90°)
 * based on the predominant direction of its connected edges.
 *
 * Rule: the bus bar should be PERPENDICULAR to the main flow of edges.
 *   - Edges mostly horizontal → vertical bus (90°)
 *   - Edges mostly vertical → horizontal bus (0°)
 *   - No edges / tie → horizontal (0°)
 */
function _computeBusOrientations(layouted, busH, eqSpace) {
    // With the deterministic PowerFactory grid layout, orientation is
    // already set per bus from Python — keep it.
    if (currentData && currentData.elkGraph
        && currentData.elkGraph.precomputedLayout) {
        return;
    }
    var edgeDirs = {};
    Object.keys(busLayout).forEach(function(bid) {
        edgeDirs[bid] = { h: 0, v: 0 };
    });

    if (layouted.edges) {
        layouted.edges.forEach(function(edge) {
            var srcId = (edge.sources && edge.sources[0]) || '';
            var tgtId = (edge.targets && edge.targets[0]) || '';
            var src = busLayout[srcId];
            var tgt = busLayout[tgtId];
            if (!src || !tgt) return;

            var dx = Math.abs((tgt.x + tgt.w / 2) - (src.x + src.w / 2));
            var dy = Math.abs(tgt.y - src.y);

            if (dx > dy) {
                if (edgeDirs[srcId]) edgeDirs[srcId].h++;
                if (edgeDirs[tgtId]) edgeDirs[tgtId].h++;
            } else {
                if (edgeDirs[srcId]) edgeDirs[srcId].v++;
                if (edgeDirs[tgtId]) edgeDirs[tgtId].v++;
            }
        });
    }

    Object.keys(busLayout).forEach(function(bid) {
        var bl = busLayout[bid];
        var dirs = edgeDirs[bid] || { h: 0, v: 0 };

        // More horizontal edges → vertical bus (perpendicular to flow)
        if (dirs.h > dirs.v) {
            bl.orientation = 90;
            bl.barLen = bl.elkH;
        } else {
            bl.orientation = 0;
            bl.barLen = bl.elkW;
        }
    });
}


// ══════════════════════════════════════════════════════════════════
// Edge endpoint correction — rebuild clean orthogonal routes
// ══════════════════════════════════════════════════════════════════

/**
 * After ELK layout, edge section endpoints connect to the full node
 * bounding box (which includes the equipment area below the bus bar).
 *
 * Instead of patching ELK's bend points (which creates zigzags), we
 * compute the correct connection face for each bus bar and then build
 * a clean orthogonal route from scratch.
 */
function _fixEdgeEndpoints(layouted, busH) {
    if (!layouted.edges) return;

    // Phase 1: compute natural exit points and collect per-bus connections
    var busConns = {};  // busId → [{edge, isStart, face}]

    layouted.edges.forEach(function(edge) {
        var srcId = (edge.sources && edge.sources[0]) || '';
        var tgtId = (edge.targets && edge.targets[0]) || '';
        var src = busLayout[srcId];
        var tgt = busLayout[tgtId];
        if (!edge.sections || !src || !tgt) return;

        var srcFace = _getBusFace(src, tgt, busH);
        var tgtFace = _getBusFace(tgt, src, busH);

        // Store faces on edge for phase 3
        edge._srcFace = srcFace;
        edge._tgtFace = tgtFace;

        // Group ALL connections by bus (not by side — opposite-side
        // connections still land on the same bar and can overlap).
        // ``other`` lets Phase 2 sort connections by the location of
        // the OPPOSITE endpoint, which gives a natural left→right /
        // top→bottom ordering and reduces edge crossings.
        if (!busConns[srcId]) busConns[srcId] = [];
        busConns[srcId].push({ face: srcFace, other: tgtFace });

        if (!busConns[tgtId]) busConns[tgtId] = [];
        busConns[tgtId].push({ face: tgtFace, other: srcFace });
    });

    // Phase 2: distribute edge connections UNIFORMLY along each bar,
    // around the fixed equipment stub positions. Starting from ELK's
    // natural endpoints and just spacing them out leaves the rest of
    // the bar empty when ELK clusters multiple edges at one point.
    var minSpacing = 18;

    Object.keys(busConns).forEach(function(busId) {
        var bl = busLayout[busId];
        if (!bl) return;

        var conns = busConns[busId];
        var isVert = bl.orientation === 90;
        var axis = isVert ? 'y' : 'x';
        var barStart = isVert ? bl.y : bl.x;
        var barLen = bl.barLen;
        var margin = 15;
        var lo = barStart + margin;
        var hi = barStart + barLen - margin;

        // Sort edge connections by the position of the OTHER endpoint
        // along the bar's axis — keeps edges going "left" to the left
        // half of the bar, edges going "right" to the right half, which
        // minimizes crossings naturally.
        conns.forEach(function(c) {
            // Pick a stable secondary key from the original face
            // (whatever ELK gave us) so identical primaries stay stable.
            var other = c.other;
            var secondary = other ? other[axis] : c.face[axis];
            c._sortKey = secondary;
        });
        conns.sort(function(a, b) { return a._sortKey - b._sortKey; });

        // Equipment stub positions act as anchors that push edge
        // connections into the gaps between (and around) them.
        var equipPos = _getEquipStubPositions(bl, isVert);
        equipPos.sort(function(a, b) { return a - b; });

        // Build segments of free space along the bar (between equipment
        // anchors and the bar ends) and distribute edges proportionally
        // to segment length so the whole bar is used.
        var anchors = [lo].concat(equipPos).concat([hi]);
        var nConns = conns.length;
        if (nConns === 0) return;

        // Total free length excluding the small zone around each
        // equipment stub (we keep edges away from stubs by minSpacing).
        var segments = [];
        var totalFree = 0;
        for (var s = 0; s < anchors.length - 1; s++) {
            var a = anchors[s];
            var b = anchors[s + 1];
            // Skip the zero-length endpoint anchors at lo/hi
            var segLo = (s === 0) ? a : a + minSpacing;
            var segHi = (s === anchors.length - 2) ? b : b - minSpacing;
            if (segHi <= segLo) continue;
            segments.push({ lo: segLo, hi: segHi, len: segHi - segLo });
            totalFree += segHi - segLo;
        }
        if (segments.length === 0) {
            // Fallback: distribute uniformly across the whole bar
            segments.push({ lo: lo, hi: hi, len: hi - lo });
            totalFree = hi - lo;
        }

        // Allocate connections to segments proportionally to length
        var connIdx = 0;
        for (var sg = 0; sg < segments.length && connIdx < nConns; sg++) {
            var seg = segments[sg];
            var share = (sg === segments.length - 1)
                ? (nConns - connIdx)
                : Math.max(1, Math.round(nConns * seg.len / totalFree));
            share = Math.min(share, nConns - connIdx);
            // Place ``share`` connections evenly within the segment
            for (var k = 0; k < share; k++) {
                var t = (share === 1) ? 0.5 : (k + 0.5) / share;
                var pos = seg.lo + t * seg.len;
                conns[connIdx].face[axis] = pos;
                connIdx++;
            }
        }
        // If any connections left over (rounding), pin them at hi
        while (connIdx < nConns) {
            conns[connIdx].face[axis] = hi;
            connIdx++;
        }
    });

    // Phase 3: apply final face positions and build routes
    layouted.edges.forEach(function(edge) {
        if (!edge._srcFace || !edge._tgtFace || !edge.sections) return;
        // If Python pre-assigned a horizontal lane Y for this edge,
        // use it instead of midpoint Y so all inter-row edges in the
        // same gap don't pile onto the same horizontal line.
        var laneY = edge.properties && edge.properties.laneY;
        edge.sections.forEach(function(sec) {
            sec.startPoint = edge._srcFace;
            sec.endPoint = edge._tgtFace;
            sec.bendPoints = _buildOrthogonalRoute(
                edge._srcFace, edge._tgtFace, laneY
            );
        });
        delete edge._srcFace;
        delete edge._tgtFace;
    });
}

/** X of the first equipment stub below a horizontal bar: the row is
 *  centred on the bar, or on ``equipCenter`` when the layout set one. */
function _equipStartX(bl, rowW, eqSpace) {
    var c = (bl.equipCenter != null) ? bl.equipCenter : bl.barLen / 2;
    return bl.x + c - rowW / 2 + eqSpace / 2;
}

/** Get equipment stub positions along the bar axis for a bus. */
function _getEquipStubPositions(bl, isVert) {
    var equips = bl.equips || [];
    var nEq = equips.length;
    if (nEq === 0) return [];

    var barLen = bl.barLen;
    var eqSpace = 72;  // matches C.equipSpacing default
    var positions = [];

    if (isVert) {
        var vertSpace = Math.min(eqSpace, barLen / Math.max(nEq, 1));
        var startY = (barLen - (nEq - 1) * vertSpace) / 2;
        for (var i = 0; i < nEq; i++) {
            positions.push(bl.y + startY + i * vertSpace);
        }
    } else {
        var rowW = nEq * eqSpace;
        var startX = _equipStartX(bl, rowW, eqSpace);
        for (var i = 0; i < nEq; i++) {
            positions.push(startX + i * eqSpace);
        }
    }
    return positions;
}

/**
 * Determine the connection point on a bus bar facing toward the other bus.
 * ALWAYS exits perpendicular to the bar axis:
 *   - Horizontal bus (0°): exit from top or bottom face (vertical departure)
 *   - Vertical bus (90°): exit from left or right face (horizontal departure)
 *
 * Returns { x, y, dir } where dir is 'up'|'down'|'left'|'right'.
 */
function _getBusFace(bl, other, busH) {
    var isVert = bl.orientation === 90;
    var barLen = bl.barLen;

    // Other bus bar center
    var oVert = other.orientation === 90;
    var oBarLen = other.barLen;
    var ocx = oVert ? other.x + busH / 2 : other.x + oBarLen / 2;
    var ocy = oVert ? other.y + oBarLen / 2 : other.y + busH / 2;

    if (isVert) {
        // Vertical bar runs top→bottom: exit LEFT or RIGHT (perpendicular)
        var busCx = bl.x + busH / 2;
        var dx = ocx - busCx;
        var exitX = dx >= 0 ? bl.x + busH : bl.x;
        var exitY = _clamp(ocy, bl.y + 15, bl.y + barLen - 15);
        return { x: exitX, y: exitY, dir: dx >= 0 ? 'right' : 'left' };
    } else {
        // Horizontal bar runs left→right: exit TOP or BOTTOM (perpendicular)
        var busCy = bl.y + busH / 2;
        var dy = ocy - busCy;
        var exitX2 = _clamp(ocx, bl.x + 15, bl.x + barLen - 15);
        var exitY2 = dy >= 0 ? bl.y + busH : bl.y;
        return { x: exitX2, y: exitY2, dir: dy >= 0 ? 'down' : 'up' };
    }
}

/**
 * Build a clean orthogonal route between two connection points.
 * Uses the exit direction (dir) from each endpoint to ensure edges
 * always depart/arrive perpendicular to bus bars.
 *
 * Returns an array of bend points.
 */
function _buildOrthogonalRoute(start, end, laneY) {
    var dx = end.x - start.x;
    var dy = end.y - start.y;
    var absDx = Math.abs(dx);
    var absDy = Math.abs(dy);

    var sDir = start.dir || 'down';
    var eDir = end.dir || 'up';
    var sVert = (sDir === 'up' || sDir === 'down');
    var eVert = (eDir === 'up' || eDir === 'down');
    var stub = 35;  // minimum distance before first turn

    // Already aligned on one axis → straight line
    if (absDx < 3 && sVert && eVert) return [];
    if (absDy < 3 && !sVert && !eVert) return [];

    if (sVert && eVert) {
        // Both exit vertically → horizontal connecting segment (Z/S or U shape)
        if (sDir !== eDir) {
            // Opposite (e.g. down↔up): Z/S-shape at the assigned lane Y
            // (each edge gets a unique laneY so they don't stack).
            var midY = (typeof laneY === 'number')
                ? laneY
                : (start.y + end.y) / 2;
            return [
                { x: start.x, y: midY },
                { x: end.x, y: midY }
            ];
        } else {
            // Same direction (e.g. both down): U-shape
            var extY = (sDir === 'down')
                ? Math.max(start.y, end.y) + stub
                : Math.min(start.y, end.y) - stub;
            return [
                { x: start.x, y: extY },
                { x: end.x, y: extY }
            ];
        }
    }

    if (!sVert && !eVert) {
        // Both exit horizontally → vertical connecting segment
        if (sDir !== eDir) {
            var midX = (start.x + end.x) / 2;
            return [
                { x: midX, y: start.y },
                { x: midX, y: end.y }
            ];
        } else {
            var extX = (sDir === 'right')
                ? Math.max(start.x, end.x) + stub
                : Math.min(start.x, end.x) - stub;
            return [
                { x: extX, y: start.y },
                { x: extX, y: end.y }
            ];
        }
    }

    // Mixed: one vertical exit, one horizontal exit → L-shape (1 bend)
    if (sVert) {
        // Start goes vertical, end goes horizontal → bend at (start.x, end.y)
        return [{ x: start.x, y: end.y }];
    } else {
        // Start goes horizontal, end goes vertical → bend at (end.x, start.y)
        return [{ x: end.x, y: start.y }];
    }
}


// ══════════════════════════════════════════════════════════════════
// Drawing: Node groups (substation backgrounds)
// ══════════════════════════════════════════════════════════════════

/** Frame of a substation group in diagram space, { x, y, w, h }, or null. */
var _frameEdges = null;   // the edges being drawn (set by render)

function _frameRect(ng, busH, stubLen, eqSize) {
    var busIds = ng.busIds || [];
    var minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
    busIds.forEach(function(bid) {
        var bl = busLayout[bid];
        if (!bl) return;
        var nEq = bl.equips.length;
        var isVert = bl.orientation === 90;
        var barLen = bl.barLen;

        if (isVert) {
            // Vertical bus: bar is tall, equipment extends to the right
            var eqExtentX = nEq > 0 ? busH + stubLen + eqSize + 60 : busH + 10;
            minX = Math.min(minX, bl.x - 60);  // label space to the left
            minY = Math.min(minY, bl.y);
            maxX = Math.max(maxX, bl.x + eqExtentX);
            maxY = Math.max(maxY, bl.y + barLen);
        } else {
            // Horizontal bus: bar is wide, equipment extends below
            var eqExtentY = nEq > 0 ? busH + stubLen + eqSize + 20 : busH + 10;
            minX = Math.min(minX, bl.x);
            minY = Math.min(minY, bl.y - 18);  // label space above
            maxX = Math.max(maxX, bl.x + barLen);
            maxY = Math.max(maxY, bl.y + eqExtentY);
        }
    });
    if (minX === Infinity) return null;

    // Routes inside the substation (lines between its bars, transformers
    // taken past a bar in between) stay inside the frame, with room for a
    // routed transformer's windings and rating, as the Python layout
    // reserved for the block.
    var inside = {};
    busIds.forEach(function(b) { inside[b] = true; });
    (_frameEdges || []).forEach(function(e) {
        if (!inside[e.sources[0]] || !inside[e.targets[0]]) return;
        var p = e.properties || {};
        var px = (p.edgeType === 'transformer' && !p.transformerVertical) ? 50 : 10;
        (e.sections || []).forEach(function(sec) {
            [sec.startPoint, sec.endPoint].concat(sec.bendPoints || []).forEach(function(q) {
                minX = Math.min(minX, q.x - px); maxX = Math.max(maxX, q.x + px);
                minY = Math.min(minY, q.y - 10); maxY = Math.max(maxY, q.y + 10);
            });
        });
    });

    var pad = 30, titleH = 28;
    return { x: minX - pad, y: minY - pad - titleH,
             w: maxX - minX + 2 * pad, h: maxY - minY + 2 * pad + titleH };
}

function _drawNodeGroup(layer, ng, busH, stubLen, eqSize, eqSpace) {
    var busIds = ng.busIds || [];
    var fr = _frameRect(ng, busH, stubLen, eqSize);
    if (!fr) return;
    var gx = fr.x, gy = fr.y, gw = fr.w, gh = fr.h;

    // Group outline (no fill, no shadow)
    layer.append('rect')
        .attr('class', 'node-group-bg')
        .attr('x', gx).attr('y', gy)
        .attr('width', gw).attr('height', gh)
        .attr('rx', 6)
        .attr('fill', 'none')
        .attr('stroke', T.groupBorder)
        .attr('stroke-width', 1.2)
        .attr('stroke-dasharray', '6,3');

    // Overview name (drawn at a fixed screen size while titles are hidden).
    var maxKv = 0;
    busIds.forEach(function(bid) {
        var bl = busLayout[bid];
        if (bl && bl.voltageKv > maxKv) maxKv = bl.voltageKv;
    });
    // Names that are only an imported identifier ("Substation way/424481948")
    // yield to real names.
    var idOnly = /\d{5,}/.test(ng.name || '');
    _frames.push({ name: ng.name || '', key: _groupKey(ng), x: gx, y: gy, w: gw, h: gh,
                   prio: (idOnly ? 0 : 1e12) + maxKv * 1e6 + busIds.length * 1e3
                         + Math.min(999, gw * gh / 1e4) });

    // Title label
    var titleText = ng.name;
    layer.append('text')
        .attr('class', 'group-title')
        .attr('x', gx + 10).attr('y', gy + 16)
        .attr('font-family', 'Segoe UI, Roboto, sans-serif')
        .attr('font-size', '11px')
        .attr('font-weight', '700')
        .attr('letter-spacing', '0.3px')
        .attr('fill', T.groupTitle)
        .text(titleText);
}


// ══════════════════════════════════════════════════════════════════
// Drawing: Bus bars (thick-line PowerFactory style)
// ══════════════════════════════════════════════════════════════════

function _drawBus(gBuses, gStubs, gEquip, bid, busH, stubLen, eqSize, eqSpace) {
    var bl = busLayout[bid];
    var equips = bl.equips;
    var nEq = equips.length;
    var isVert = bl.orientation === 90;
    var barLen = bl.barLen;

    // ── Bus bar group ──
    var busG = gBuses.append('g')
        .attr('class', 'bus-bar')
        .attr('transform', 'translate(' + bl.x + ',' + bl.y + ')')
        .style('cursor', 'pointer');

    if (isVert) {
        // ═══ VERTICAL bus bar ═══
        var barX = busH / 2;

        // Border stroke (darker, wider — gives "depth" to distinguish from edges)
        busG.append('line')
            .attr('class', 'bus-bar-border')
            .attr('x1', barX).attr('y1', 0)
            .attr('x2', barX).attr('y2', barLen)
            .attr('stroke', _darken(bl.color, 0.3))
            .attr('stroke-width', 7)
            .attr('stroke-linecap', 'round');

        // Main vertical bus line
        busG.append('line')
            .attr('class', 'bus-bar-line')
            .attr('x1', barX).attr('y1', 0)
            .attr('x2', barX).attr('y2', barLen)
            .attr('stroke', bl.color)
            .attr('stroke-width', 5)
            .attr('stroke-linecap', 'round');

        // End caps
        busG.append('circle').attr('cx', barX).attr('cy', 0)
            .attr('r', 4.5).attr('fill', bl.color)
            .attr('stroke', _darken(bl.color, 0.3)).attr('stroke-width', 1);
        busG.append('circle').attr('cx', barX).attr('cy', barLen)
            .attr('r', 4.5).attr('fill', bl.color)
            .attr('stroke', _darken(bl.color, 0.3)).attr('stroke-width', 1);

        // Hit area
        busG.append('rect').attr('class', 'bus-bar-rect')
            .attr('x', -6).attr('y', -4)
            .attr('width', busH + 12).attr('height', barLen + 8)
            .attr('fill', 'transparent');

        if (labelsVisible) {
            // Voltage label — to the LEFT of vertical bar, tight to bar
            if (bl.voltageKv) {
                busG.append('text').attr('class', 'data-label')
                    .attr('x', -6).attr('y', barLen / 2 - 6)
                    .attr('text-anchor', 'end').attr('dominant-baseline', 'auto')
                    .attr('font-family', 'Segoe UI, Roboto, sans-serif')
                    .attr('font-size', '10px').attr('font-weight', '700')
                    .attr('fill', bl.color)
                    .text(bl.voltageKv + ' kV');
            }
            // Bus name — to the LEFT, below voltage
            busG.append('text').attr('class', 'data-label')
                .attr('x', -6).attr('y', barLen / 2 + 8)
                .attr('text-anchor', 'end').attr('dominant-baseline', 'auto')
                .attr('font-family', 'Segoe UI, Roboto, sans-serif')
                .attr('font-size', '9px')
                .attr('fill', T.labelText).attr('opacity', 0.75)
                .text(bl.label);
        }

        // ── Equipment column to the RIGHT ──
        if (nEq > 0) {
            var vertSpace = Math.min(eqSpace, barLen / Math.max(nEq, 1));
            var startY = (barLen - (nEq - 1) * vertSpace) / 2;
            var stubLeft = busH;
            var eqCenterX = bl.x + stubLeft + stubLen + eqSize / 2;

            equips.forEach(function(eq, idx) {
                var cy = bl.y + startY + idx * vertSpace;

                // Horizontal stub
                gStubs.append('line')
                    .attr('x1', bl.x + stubLeft).attr('y1', cy)
                    .attr('x2', bl.x + stubLeft + stubLen).attr('y2', cy)
                    .attr('stroke', T.stubLine).attr('stroke-width', 2);

                // Connection dot at bus bar
                gStubs.append('circle')
                    .attr('cx', bl.x + stubLeft).attr('cy', cy)
                    .attr('r', 4).attr('fill', bl.color)
                    .attr('stroke', _darken(bl.color, 0.25)).attr('stroke-width', 1);

                // Equipment symbol
                var eqG = gEquip.append('g').attr('class', 'equipment')
                    .attr('transform', 'translate(' + eqCenterX + ',' + cy + ')')
                    .style('cursor', 'pointer');

                _drawSymbol(eqG, eq, eqSize, 'right');

                // Register equipment circle as obstacle
                _addObstacle(eqCenterX - eqSize / 2, cy - eqSize / 2,
                             eqCenterX + eqSize / 2, cy + eqSize / 2);

                // Sublabel to the RIGHT of symbol, collision-aware
                if (labelsVisible && eq.sublabel) {
                    var slW = eq.sublabel.length * 6 + 4;
                    var slH = 12;
                    var slPref = _placeLabel(eqCenterX + eqSize / 2 + 6 + slW / 2, cy, slW, slH);
                    eqG.append('text').attr('class', 'data-label')
                        .attr('x', slPref.x - eqCenterX).attr('y', slPref.y - cy)
                        .attr('text-anchor', 'middle').attr('dominant-baseline', 'central')
                        .attr('font-family', 'Segoe UI, Roboto, sans-serif')
                        .attr('font-size', '9px').attr('font-weight', '600')
                        .attr('fill', T.labelText).text(eq.sublabel);
                }

                _wireEquipInteraction(eqG, eq, bid);
                elementRegistry[eq.elementType + ':' + eq.elementId] = { group: eqG, props: eq };
            });
        }

    } else {
        // ═══ HORIZONTAL bus bar ═══
        var busMidY = busH / 2;

        // Border stroke (darker, wider)
        busG.append('line').attr('class', 'bus-bar-border')
            .attr('x1', 0).attr('y1', busMidY)
            .attr('x2', barLen).attr('y2', busMidY)
            .attr('stroke', _darken(bl.color, 0.3))
            .attr('stroke-width', 7)
            .attr('stroke-linecap', 'round');

        // Main horizontal bus line
        busG.append('line').attr('class', 'bus-bar-line')
            .attr('x1', 0).attr('y1', busMidY)
            .attr('x2', barLen).attr('y2', busMidY)
            .attr('stroke', bl.color)
            .attr('stroke-width', 5)
            .attr('stroke-linecap', 'round');

        // End caps
        busG.append('circle').attr('cx', 0).attr('cy', busMidY)
            .attr('r', 4.5).attr('fill', bl.color)
            .attr('stroke', _darken(bl.color, 0.3)).attr('stroke-width', 1);
        busG.append('circle').attr('cx', barLen).attr('cy', busMidY)
            .attr('r', 4.5).attr('fill', bl.color)
            .attr('stroke', _darken(bl.color, 0.3)).attr('stroke-width', 1);

        // Hit area
        busG.append('rect').attr('class', 'bus-bar-rect')
            .attr('x', -4).attr('y', -6)
            .attr('width', barLen + 8).attr('height', busH + 12)
            .attr('fill', 'transparent');

        if (labelsVisible) {
            // Both labels carry a halo of the background colour, so a line
            // reaching the bar from above breaks under the text.
            // Voltage label — ABOVE bus bar, tight to bar
            if (bl.voltageKv) {
                busG.append('text').attr('class', 'data-label')
                    .attr('x', 4).attr('y', -5)
                    .attr('text-anchor', 'start').attr('dominant-baseline', 'auto')
                    .attr('font-family', 'Segoe UI, Roboto, sans-serif')
                    .attr('font-size', '10px').attr('font-weight', '700')
                    .attr('fill', bl.color)
                    .attr('paint-order', 'stroke').attr('stroke', T.bg)
                    .attr('stroke-width', 3).attr('stroke-linejoin', 'round')
                    .text(bl.voltageKv + ' kV');
            }
            // Bus name — ABOVE, right-aligned. A line junction's bar is
            // too short for both labels: its name stays in the tooltip.
            // A name longer than the room beside the voltage is shortened.
            var name = bl.junction ? '' : _fitBusName(bl);
            if (name) busG.append('text').attr('class', 'data-label')
                .attr('x', barLen - 4).attr('y', -5)
                .attr('text-anchor', 'end').attr('dominant-baseline', 'auto')
                .attr('font-family', 'Segoe UI, Roboto, sans-serif')
                .attr('font-size', '9px')
                .attr('fill', T.labelText).attr('fill-opacity', 0.75)
                .attr('paint-order', 'stroke').attr('stroke', T.bg)
                .attr('stroke-width', 3).attr('stroke-linejoin', 'round')
                .text(name);
        }

        // ── Equipment row BELOW bus ──
        if (nEq > 0) {
            var rowW = nEq * eqSpace;
            var startX = _equipStartX(bl, rowW, eqSpace);
            var stubTop = bl.y + busH;
            var eqCenterY = stubTop + stubLen + eqSize / 2;

            equips.forEach(function(eq, idx) {
                var cx = startX + idx * eqSpace;

                // Vertical stub
                gStubs.append('line')
                    .attr('x1', cx).attr('y1', stubTop)
                    .attr('x2', cx).attr('y2', stubTop + stubLen)
                    .attr('stroke', T.stubLine).attr('stroke-width', 2);

                // Connection dot at bus bar
                gStubs.append('circle')
                    .attr('cx', cx).attr('cy', stubTop)
                    .attr('r', 4).attr('fill', bl.color)
                    .attr('stroke', _darken(bl.color, 0.25)).attr('stroke-width', 1);

                // Equipment symbol
                var eqG = gEquip.append('g').attr('class', 'equipment')
                    .attr('transform', 'translate(' + cx + ',' + eqCenterY + ')')
                    .style('cursor', 'pointer');

                _drawSymbol(eqG, eq, eqSize, 'down');

                // Register equipment circle as obstacle
                _addObstacle(cx - eqSize / 2, eqCenterY - eqSize / 2,
                             cx + eqSize / 2, eqCenterY + eqSize / 2);

                // Sublabel BELOW symbol, collision-aware
                if (labelsVisible && eq.sublabel) {
                    var slW2 = eq.sublabel.length * 6 + 4;
                    var slH2 = 12;
                    var slPref2 = _placeLabel(cx, eqCenterY + eqSize / 2 + 14, slW2, slH2);
                    eqG.append('text').attr('class', 'data-label')
                        .attr('x', slPref2.x - cx).attr('y', slPref2.y - eqCenterY)
                        .attr('text-anchor', 'middle')
                        .attr('font-family', 'Segoe UI, Roboto, sans-serif')
                        .attr('font-size', '9px').attr('font-weight', '600')
                        .attr('fill', T.labelText).text(eq.sublabel);
                }

                _wireEquipInteraction(eqG, eq, bid);
                elementRegistry[eq.elementType + ':' + eq.elementId] = { group: eqG, props: eq };
            });
        }
    }

    // ── Common: interaction ──
    busG.on('click', function(event) {
        event.stopPropagation();
        // The second click of a double-click adds nothing more.
        if (event.detail > 1 && _isAddMode()) return;
        if (_onBarEditClick(bid, bl)) return;
        _selectElement('bus', bl.elementId, busG);
    }).on('contextmenu', function(event) {
        _showCtxMenu('bus', bl.elementId, bid, event);
    }).on('mouseenter', function(event) {
        _showTooltip(event, bl.label, bl.voltageKv ? bl.voltageKv + ' kV' : '');
    }).on('mouseleave', _hideTooltip);

    elementRegistry['bus:' + bl.elementId] = { group: busG, props: bl };
}

/**
 * Draw a symbol inside an equipment group.
 * @param stubDir  'down' (horizontal bus, stub from above) or 'right' (vertical bus, stub from left)
 */
function _drawSymbol(eqG, eq, eqSize, stubDir) {
    var sym = sldSymbols[eq.symbolType];
    if (sym) {
        sym(eqG, eqSize, eq.color, stubDir || 'down');
    } else {
        eqG.append('circle').attr('r', eqSize / 2 - 2)
            .attr('fill', '#fff').attr('stroke', eq.color || '#888').attr('stroke-width', 2);
        eqG.append('text').attr('text-anchor', 'middle').attr('dominant-baseline', 'central')
            .attr('font-size', eqSize * 0.35).attr('fill', eq.color || '#888').text('?');
    }
}

/** Wire click/hover events for an equipment symbol on bar ``bid``. */
function _wireEquipInteraction(eqG, eq, bid) {
    eqG.on('click', function(event) {
        event.stopPropagation();
        _selectElement(eq.elementType, eq.elementId, eqG);
    }).on('contextmenu', function(event) {
        if (_CTX_TYPES[eq.elementType]) _showCtxMenu(eq.elementType, eq.elementId, bid, event);
    }).on('mouseenter', function(event) {
        var sub = eq.sublabel || '';
        if (eq.fuel) sub = eq.fuel + (sub ? ' \u00b7 ' + sub : '');
        _showTooltip(event, eq.label || eq.symbolType, sub);
        if (sldBridge) sldBridge.on_element_hovered(eq.elementType || '', eq.elementId || '');
    }).on('mouseleave', _hideTooltip);
}


// ══════════════════════════════════════════════════════════════════
// Drawing: Edges (transmission lines, transformers, converters)
// ══════════════════════════════════════════════════════════════════

function _edgeMidpoint(sections) {
    var pts = [];
    sections.forEach(function(sec) {
        pts.push(sec.startPoint);
        if (sec.bendPoints) sec.bendPoints.forEach(function(bp) { pts.push(bp); });
        pts.push(sec.endPoint);
    });
    if (pts.length === 0) return { x: 0, y: 0 };
    if (pts.length === 1) return pts[0];

    var totalLen = 0;
    var segs = [];
    for (var i = 1; i < pts.length; i++) {
        var dx = pts[i].x - pts[i - 1].x, dy = pts[i].y - pts[i - 1].y;
        var d = Math.sqrt(dx * dx + dy * dy);
        segs.push({ from: pts[i - 1], to: pts[i], len: d });
        totalLen += d;
    }
    var half = totalLen / 2, acc = 0;
    for (var j = 0; j < segs.length; j++) {
        if (acc + segs[j].len >= half) {
            var t = segs[j].len > 0 ? (half - acc) / segs[j].len : 0;
            return {
                x: segs[j].from.x + t * (segs[j].to.x - segs[j].from.x),
                y: segs[j].from.y + t * (segs[j].to.y - segs[j].from.y),
            };
        }
        acc += segs[j].len;
    }
    return pts[pts.length - 1];
}

/**
 * Draw one deferred edge label. Transmission lines carry their label INLINE,
 * breaking the line as ``----[Label]----`` along a horizontal stretch (an
 * opaque box hides the line behind the text); transformers/converters keep
 * their label just below the IEC symbol. Either way the label avoids every
 * element except its own line (obstacles tagged with the edge's id).
 */
function _drawPendingLabel(e) {
    var props = e.props;
    if (!props.label) return;
    var labelW = props.label.length * 6.5 + 16;
    var labelH = 18;
    var labelX, labelY, inline = false;
    var hseg = (e.edgeType === 'transmission') ? _longestHSeg(e.sections) : null;
    if (hseg && hseg.len > labelW * 0.4) {
        var p = _placeLabelInline(hseg.x0, hseg.x1, hseg.y, labelW, labelH, e.owner);
        labelX = p.x; labelY = p.y; inline = true;
    } else {
        labelX = e.mid.x;
        labelY = e.mid.y;
        // Transformer/converter labels sit BELOW their symbol, centred on the
        // element's own X so they don't reach into a neighbour.
        if (e.edgeType === 'transformer') labelY = e.mid.y + 34;
        else if (e.edgeType === 'converter') labelY = e.mid.y + 32;
        var placed = _placeLabel(labelX, labelY, labelW, labelH, e.owner);
        labelX = placed.x;
        labelY = placed.y;
    }

    var lg = e.g.append('g').attr('class', 'lod-label');
    lg.append('rect')
        .attr('x', labelX - labelW / 2).attr('y', labelY - 9)
        .attr('width', labelW).attr('height', labelH).attr('rx', 4)
        .attr('fill', T.edgeLabelBg).attr('stroke', e.color)
        .attr('stroke-width', 0.8).attr('opacity', inline ? 1 : 0.95);
    lg.append('text')
        .attr('x', labelX).attr('y', labelY + 1)
        .attr('text-anchor', 'middle').attr('dominant-baseline', 'central')
        .attr('font-family', 'Segoe UI, Roboto, sans-serif')
        .attr('font-size', '10px').attr('font-weight', '600')
        .attr('fill', e.color).text(props.label);
}

/**
 * Longest horizontal run of an edge, as { x0, x1, y, len }, or null if the
 * edge has no horizontal segment. Used to sit a line's label cleanly ON the
 * line (``----[Label]----``) along a straight horizontal stretch.
 */
function _longestHSeg(sections) {
    var pts = [];
    sections.forEach(function(sec) {
        pts.push(sec.startPoint);
        if (sec.bendPoints) sec.bendPoints.forEach(function(bp) { pts.push(bp); });
        pts.push(sec.endPoint);
    });
    var best = null, bestLen = -1;
    for (var i = 1; i < pts.length; i++) {
        var a = pts[i - 1], b = pts[i];
        if (Math.abs(a.y - b.y) < 0.5) {
            var len = Math.abs(a.x - b.x);
            if (len > bestLen) { bestLen = len; best = { x0: a.x, x1: b.x, y: a.y, len: len }; }
        }
    }
    return best;
}

/**
 * Spot for an inline symbol of half-size (hw, hh), measured along the line,
 * on a routed polyline. Inner segments only (the end stubs run into bars),
 * vertical ones first, longest first; on each, the midpoint and then
 * positions sliding along the segment, until one clears every obstacle
 * placed so far (parallel circuits would otherwise stack their symbols on
 * the same spot). Returns {x, y, vertical} or null.
 */
function _placeOnRoute(sections, hw, hh, ignoreOwner) {
    var pts = [];
    sections.forEach(function(sec) {
        pts.push(sec.startPoint);
        if (sec.bendPoints) sec.bendPoints.forEach(function(bp) { pts.push(bp); });
        pts.push(sec.endPoint);
    });
    var segs = [];
    for (var i = 2; i < pts.length - 1; i++) {
        var a = pts[i - 1], b = pts[i];
        var vertical = Math.abs(a.x - b.x) < 0.5;
        var len = vertical ? Math.abs(a.y - b.y) : Math.abs(a.x - b.x);
        if (len >= 2 * hh + 8) segs.push({ a: a, b: b, vertical: vertical, len: len });
    }
    segs.sort(function(p, q) {
        if (p.vertical !== q.vertical) return p.vertical ? -1 : 1;
        return q.len - p.len;
    });
    for (var k = 0; k < segs.length; k++) {
        var sg = segs[k];
        var mx = (sg.a.x + sg.b.x) / 2, my = (sg.a.y + sg.b.y) / 2;
        var room = sg.len / 2 - hh - 4;
        var offs = [0];
        for (var d = 2 * hh + 6; d <= room; d += 2 * hh + 6) { offs.push(d); offs.push(-d); }
        for (var j = 0; j < offs.length; j++) {
            var x = sg.vertical ? mx : mx + offs[j];
            var y = sg.vertical ? my + offs[j] : my;
            var bx = sg.vertical ? hw : hh, by = sg.vertical ? hh : hw;
            if (!_overlapsAny(x - bx, y - by, x + bx, y + by, 2, ignoreOwner)) {
                return { x: x, y: y, vertical: sg.vertical };
            }
        }
    }
    return null;
}

/**
 * Place a label inline ON a horizontal line segment, centred and breaking the
 * line. Tries the segment midpoint first, then slides left/right ALONG the
 * line to dodge other elements (never perpendicular, so it stays on the line).
 */
function _placeLabelInline(x0, x1, y, w, h, ignoreOwner) {
    var hw = w / 2, hh = h / 2, margin = 2;
    var lo = Math.min(x0, x1), hi = Math.max(x0, x1), midX = (lo + hi) / 2;
    var cands = [midX];
    var step = hw + 6;
    for (var d = step; d <= (hi - lo) / 2 + step; d += step) {
        cands.push(midX + d);
        cands.push(midX - d);
    }
    for (var i = 0; i < cands.length; i++) {
        var cx = cands[i];
        if (!_overlapsAny(cx - hw, y - hh, cx + hw, y + hh, margin, ignoreOwner)) {
            _addObstacle(cx - hw, y - hh, cx + hw, y + hh, 'label');
            return { x: cx, y: y };
        }
    }
    // Fallback: centre on the segment even if crowded (still on the line).
    _addObstacle(midX - hw, y - hh, midX + hw, y + hh, 'label');
    return { x: midX, y: y };
}

/**
 * Build an SVG path with rounded corners at bend points.
 */
function _buildRoundedPath(sections, radius) {
    var allPts = [];
    sections.forEach(function(sec) {
        allPts.push(sec.startPoint);
        if (sec.bendPoints) sec.bendPoints.forEach(function(bp) { allPts.push(bp); });
        allPts.push(sec.endPoint);
    });

    if (allPts.length < 2) return '';
    if (allPts.length === 2) {
        return 'M' + allPts[0].x + ',' + allPts[0].y +
               ' L' + allPts[1].x + ',' + allPts[1].y;
    }

    var d = 'M' + allPts[0].x + ',' + allPts[0].y;

    for (var i = 1; i < allPts.length - 1; i++) {
        var prev = allPts[i - 1];
        var curr = allPts[i];
        var next = allPts[i + 1];

        var dx1 = prev.x - curr.x, dy1 = prev.y - curr.y;
        var dx2 = next.x - curr.x, dy2 = next.y - curr.y;
        var d1 = Math.sqrt(dx1 * dx1 + dy1 * dy1);
        var d2 = Math.sqrt(dx2 * dx2 + dy2 * dy2);

        var r = Math.min(radius, d1 / 2, d2 / 2);
        if (r < 1) {
            d += ' L' + curr.x + ',' + curr.y;
            continue;
        }

        // Points on segments, distance r from the corner
        var p1x = curr.x + (dx1 / d1) * r;
        var p1y = curr.y + (dy1 / d1) * r;
        var p2x = curr.x + (dx2 / d2) * r;
        var p2y = curr.y + (dy2 / d2) * r;

        d += ' L' + p1x + ',' + p1y;
        d += ' Q' + curr.x + ',' + curr.y + ' ' + p2x + ',' + p2y;
    }

    d += ' L' + allPts[allPts.length - 1].x + ',' + allPts[allPts.length - 1].y;
    return d;
}

function _drawEdge(layer, edge, busH) {
    var props = edge.properties || {};
    var edgeType = props.edgeType || 'transmission';
    var color = props.color || T.edgeLine;
    var sections = edge.sections || [];
    if (sections.length === 0) return;

    // Verify connectivity
    var srcId = (edge.sources && edge.sources[0]) || '';
    var tgtId = (edge.targets && edge.targets[0]) || '';
    var stub = props.stubEnd ? props : null;   // one end outside the open substation
    if (stub ? !busLayout[stub.stubEnd === 'target' ? srcId : tgtId]
             : (!busLayout[srcId] || !busLayout[tgtId])) return;

    var edgeOwner = edge.id || (srcId + '->' + tgtId);
    // Register this line's path as an obstacle (tagged with its own id) so
    // every OTHER label avoids it, while this line's own label may still sit
    // on it (the label pass ignores obstacles owned by its edge).
    _addEdgeObstacles(sections, edgeOwner);

    // Build SVG path with rounded corners
    var pathD = _buildRoundedPath(sections, 8);

    var g = layer.append('g').attr('class', 'edge edge-' + edgeType)
        .style('cursor', 'pointer');

    // Invisible wider hit area for easier click/hover
    g.append('path')
        .attr('class', 'edge-hit-area')
        .attr('d', pathD)
        .attr('fill', 'none')
        .attr('stroke', 'transparent')
        .attr('stroke-width', 14);

    // Connection dots at bus bars (a stub has a bar at one end only)
    var sec0 = sections[0];
    var secLast = sections[sections.length - 1];
    var dots = [];
    if (!stub || stub.stubEnd === 'target') dots.push(sec0.startPoint);
    if (!stub || stub.stubEnd === 'source') dots.push(secLast.endPoint);
    dots.forEach(function(p) {
        g.append('circle')
            .attr('cx', p.x).attr('cy', p.y)
            .attr('r', 5).attr('fill', color)
            .attr('stroke', _darken(color, 0.25)).attr('stroke-width', 1);
        // Register connection dots as obstacles (owned by this edge)
        _addObstacle(p.x - 6, p.y - 6, p.x + 6, p.y + 6, edgeOwner);
    });

    // Edge path. Vertical transformers draw their own stubs around the
    // symbol (below) so no line crosses over the windings.
    var strokeW = edgeType === 'transmission' ? 2.5 : 2;
    // Dashed for converters; dashed + red (colour set in Python) flags a
    // transmission line whose two buses are at DIFFERENT voltages (data error).
    var dash = props.voltageMismatch ? '6,4'
             : (edgeType === 'converter' ? '8,4' : 'none');
    if (!props.transformerVertical) {
        g.append('path')
            .attr('class', 'edge-path')
            .attr('d', pathD)
            .attr('fill', 'none')
            .attr('stroke', color)
            .attr('stroke-width', strokeW)
            .attr('stroke-dasharray', dash)
            .attr('stroke-linecap', 'round')
            .attr('stroke-linejoin', 'round');
    }

    // Midpoint for symbols and labels. The symbol is an obstacle of its own,
    // so the element's label (which ignores its own line) keeps off it.
    var mid = _edgeMidpoint(sections);
    var symOwner = edgeOwner + '#symbol';

    // Transformer: two coupled windings sitting BETWEEN the two bars, always
    // vertical, with short stubs from each bar to a winding. The Python side
    // routes transformers as a clean vertical (shared X), so the symbol never
    // gets a line drawn across it.
    if (edgeType === 'transformer' && props.transformerVertical) {
        // Adjacent-level transformer: clean vertical between the two bars.
        var txx = sec0.startPoint.x;
        var yA = sec0.startPoint.y, yB = secLast.endPoint.y;
        var yTop = Math.min(yA, yB), yBot = Math.max(yA, yB);
        var tmid = (yTop + yBot) / 2;
        var r = 12, off = 8;
        var cTop = tmid - off, cBot = tmid + off;
        // Stubs: upper bar → top winding, bottom winding → lower bar.
        g.append('path').attr('class', 'edge-path')
            .attr('d', 'M' + txx + ',' + yTop + ' L' + txx + ',' + (cTop - r))
            .attr('fill', 'none').attr('stroke', color)
            .attr('stroke-width', strokeW).attr('stroke-linecap', 'round');
        g.append('path').attr('class', 'edge-path')
            .attr('d', 'M' + txx + ',' + (cBot + r) + ' L' + txx + ',' + yBot)
            .attr('fill', 'none').attr('stroke', color)
            .attr('stroke-width', strokeW).attr('stroke-linecap', 'round');
        g.append('circle').attr('cx', txx).attr('cy', cTop).attr('r', r)
            .attr('fill', T.bg).attr('stroke', color).attr('stroke-width', 2.5);
        g.append('circle').attr('cx', txx).attr('cy', cBot).attr('r', r)
            .attr('fill', T.bg).attr('stroke', color).attr('stroke-width', 2.5);
        _addObstacle(txx - r - 2, cTop - r - 2, txx + r + 2, cBot + r + 2, symOwner);
        mid = { x: txx, y: tmid };   // label sits beside the symbol
    } else if (edgeType === 'transformer') {
        // Transformer routed along channels (between two blocks, or around
        // other bars): the two coupled windings sit on the polyline, along
        // its direction, on a free spot of an inner segment.
        var r2 = 11, off2 = 8;
        var spot = stub ? stub.stubSymbol
                        : _placeOnRoute(sections, r2 + 2, off2 + r2 + 2, edgeOwner);
        var vert = spot ? spot.vertical : true;
        if (spot) mid = { x: spot.x, y: spot.y };
        var ox = vert ? 0 : off2, oy = vert ? off2 : 0;
        g.append('circle').attr('cx', mid.x - ox).attr('cy', mid.y - oy).attr('r', r2)
            .attr('fill', T.bg).attr('stroke', color).attr('stroke-width', 2.5);
        g.append('circle').attr('cx', mid.x + ox).attr('cy', mid.y + oy).attr('r', r2)
            .attr('fill', T.bg).attr('stroke', color).attr('stroke-width', 2.5);
        var hx = r2 + 2 + ox, hy = r2 + 2 + oy;
        _addObstacle(mid.x - hx, mid.y - hy, mid.x + hx, mid.y + hy, symOwner);
    }

    // Converter IEC symbol (square with ~/= or ~/Hz), on a free spot of an
    // inner segment (the route's midpoint can fall on a bar).
    if (edgeType === 'converter') {
        var cs = 20;
        var cspot = stub ? null : _placeOnRoute(sections, cs + 2, cs + 2, edgeOwner);
        if (cspot) mid = { x: cspot.x, y: cspot.y };
        g.append('rect').attr('x', mid.x - cs).attr('y', mid.y - cs)
            .attr('width', cs * 2).attr('height', cs * 2).attr('rx', 3)
            .attr('fill', T.bg).attr('stroke', color).attr('stroke-width', 2);
        g.append('line').attr('x1', mid.x - cs).attr('y1', mid.y + cs)
            .attr('x2', mid.x + cs).attr('y2', mid.y - cs)
            .attr('stroke', color).attr('stroke-width', 1.2);
        var isAcdc = (props.elementType === 'acdc_converter');
        g.append('text').attr('x', mid.x - cs * 0.4).attr('y', mid.y - cs * 0.2)
            .attr('text-anchor', 'middle').attr('dominant-baseline', 'central')
            .attr('font-size', '14px').attr('font-weight', '700').attr('fill', color)
            .text('~');
        g.append('text').attr('x', mid.x + cs * 0.4).attr('y', mid.y + cs * 0.25)
            .attr('text-anchor', 'middle').attr('dominant-baseline', 'central')
            .attr('font-size', isAcdc ? '12px' : '10px').attr('font-weight', '700')
            .attr('fill', color).text(isAcdc ? '=' : 'Hz');
        // Register converter symbol as obstacle
        _addObstacle(mid.x - cs - 2, mid.y - cs - 2, mid.x + cs + 2, mid.y + cs + 2, symOwner);
    }

    // Defer the label to the final pass (after every bar/equipment/edge is a
    // registered obstacle) so it can avoid ALL elements while still resting on
    // its own line.
    if (stub) _drawStubEnd(g, stub, color);

    // A stub's own label would crowd the neighbouring stubs: it shows the
    // far substation instead, and the line label stays in the tooltip.
    if (labelsVisible && props.label && !stub) {
        _pendingLabels.push({
            g: g, props: props, sections: sections, mid: mid,
            edgeType: edgeType, color: color, owner: edgeOwner,
        });
    }

    // Interaction
    g.on('click', function(event) {
        event.stopPropagation();
        if (props.elementType) _selectElement(props.elementType, props.elementId, g);
    }).on('contextmenu', function(event) {
        if (_CTX_TYPES[props.elementType]) {
            _showCtxMenu(props.elementType, props.elementId, null, event, [srcId, tgtId]);
        }
    }).on('mouseenter', function(event) {
        var sub = props.label || '';
        if (stub) {
            var to = _t('web.sld.tt_to_site', {name: stub.stubName});
            sub = sub ? sub + ' \u2014 ' + to : to;
        }
        _showTooltip(event, _edgeTitle(edgeType, props), sub);
    }).on('mouseleave', _hideTooltip);

    // Keyed as the Studio names the element ('line:<id>' for the results
    // overlays, 'transformer:<i>', 'acdc_converter:<i>', ...).
    if (props.elementType) {
        elementRegistry[props.elementType + ':' + props.elementId] = { group: g, props: props };
    }
}


// ══════════════════════════════════════════════════════════════════
// Legend (fixed overlay — does not zoom/pan)
// ══════════════════════════════════════════════════════════════════

/** Tooltip title of a line, transformer or converter: its type and id.
 *  The type ids (edgeType / elementType) stay as they are for Python. */
function _edgeTitle(edgeType, props) {
    var id = props.elementId || '';
    if (edgeType === 'transmission') return _t('web.sld.tt_line', {id: id});
    if (edgeType === 'transformer') return _t('web.sld.tt_transformer', {id: id});
    if (edgeType === 'converter') {
        return props.elementType === 'acdc_converter'
            ? _t('web.sld.tt_acdc_converter', {id: id})
            : _t('web.sld.tt_freq_converter', {id: id});
    }
    return _t('web.sld.tt_edge', {id: id});
}

/** Readable label of an equipment symbol type (the legend's rows). */
function _equipLabel(sym) {
    switch (sym) {
        case 'gen-renewable':    return _t('web.sld.equip_gen_renewable');
        case 'gen-nonrenewable': return _t('web.sld.equip_gen_nonrenewable');
        case 'battery':          return _t('web.sld.equip_battery');
        case 'load':             return _t('web.sld.equip_load');
        case 'electrolyzer':     return _t('web.sld.equip_electrolyzer');
        case 'acdc-converter':   return _t('web.sld.equip_acdc_converter');
        case 'freq-converter':   return _t('web.sld.equip_freq_converter');
        default:                 return sym;
    }
}

/** Readable label of an edge type (the legend's connection rows). */
function _edgeLabel(type) {
    switch (type) {
        case 'transformer': return _t('web.sld.edge_transformer');
        case 'converter':   return _t('web.sld.edge_converter');
        case 'mismatch':    return _t('web.sld.edge_voltage_mismatch');
        default:            return _t('web.sld.edge_transmission');
    }
}

/** Visual specs for edge types. */
var _edgeSpecs = {
    'transmission': { dash: 'none', sw: 2.5, sym: null },
    'transformer':  { dash: 'none', sw: 2,   sym: 'trafo' },
    'converter':    { dash: '6,3',  sw: 2,   sym: 'conv' },
    'mismatch':     { dash: '6,4',  sw: 2.5, sym: null },
};

/**
 * Draw a fixed legend in the upper-right corner of the SVG viewport.
 * Appended to `svg` (not rootGroup), so it stays in place when zooming.
 * Only shows symbols/edges/voltages that are present in the current diagram.
 */
function _drawLegend(data) {
    svg.select('.sld-legend').remove();
    if (!labelsVisible) return;

    // ── Scan diagram for present element types ──
    var equipTypes = [];
    var equipSeen = {};
    var busEquip = data.busEquipment || {};
    Object.keys(busEquip).forEach(function(bid) {
        busEquip[bid].forEach(function(eq) {
            if (!equipSeen[eq.symbolType]) {
                equipSeen[eq.symbolType] = true;
                equipTypes.push({ sym: eq.symbolType, color: eq.color || T.edgeLine });
            }
        });
    });

    // A line takes the colour of its voltage (the Voltage Levels rows), so
    // its sample is neutral: it took the colour of the first line drawn,
    // red when that line was a voltage mismatch. A mismatch line (red,
    // dashed) gets its own row.
    var edgeTypes = [];
    var edgeSeen = {};
    var mismatch = null;
    var edges = (data.elkGraph && data.elkGraph.edges) || [];
    edges.forEach(function(e) {
        var p = e.properties || {};
        var et = p.edgeType || 'transmission';
        if (p.voltageMismatch && !mismatch) {
            mismatch = { type: 'mismatch', color: p.color || T.edgeLine };
        }
        if (!edgeSeen[et]) {
            edgeSeen[et] = true;
            edgeTypes.push({ type: et,
                             color: et === 'transmission' ? T.edgeLine : (p.color || T.edgeLine) });
        }
    });
    if (mismatch) edgeTypes.push(mismatch);

    var voltages = [];
    var seenKv = {};
    Object.keys(busLayout).forEach(function(bid) {
        var bl = busLayout[bid];
        if (bl.voltageKv && !seenKv[bl.voltageKv]) {
            seenKv[bl.voltageKv] = true;
            voltages.push({ kv: bl.voltageKv, color: bl.color });
        }
    });
    voltages.sort(function(a, b) { return b.kv - a.kv; });

    // Nothing to show
    if (equipTypes.length === 0 && edgeTypes.length === 0 && voltages.length === 0) return;

    // ── Layout constants ──
    var rowH = 18;
    var padX = 10, padY = 8;
    var symColW = 32;       // width reserved for symbol/swatch column
    var textColW = 100;     // width for label text (wider for longer translations)
    equipTypes.forEach(function(et) {
        textColW = Math.max(textColW, _textWidth(_equipLabel(et.sym), 9) + 6);
    });
    edgeTypes.forEach(function(et) {
        textColW = Math.max(textColW, _textWidth(_edgeLabel(et.type), 9) + 6);
    });
    var legendW = padX + symColW + 4 + textColW + padX;
    var cw = svg.node().clientWidth || 800;

    // Count rows: title + sections
    var nRows = 0;
    var hasEquip = equipTypes.length > 0;
    var hasEdges = edgeTypes.length > 0;
    var hasVolts = voltages.length > 0;
    if (hasEquip) nRows += 1 + equipTypes.length;   // header + items
    if (hasEdges) nRows += 1 + edgeTypes.length;
    if (hasVolts) nRows += 1 + voltages.length;

    var titleH = 20;
    var legendH = titleH + nRows * rowH + padY * 2;
    var lx = cw - legendW - 12;
    var ly = 12;

    var lg = svg.append('g').attr('class', 'sld-legend')
        .attr('transform', 'translate(' + lx + ',' + ly + ')');

    // ── Background ──
    lg.append('rect')
        .attr('x', -1).attr('y', -1)
        .attr('width', legendW + 2).attr('height', legendH + 2)
        .attr('rx', 6).attr('fill', 'rgba(0,0,0,0.03)').attr('stroke', 'none');
    lg.append('rect')
        .attr('width', legendW).attr('height', legendH)
        .attr('rx', 6)
        .attr('fill', 'rgba(255,255,255,0.92)')
        .attr('stroke', T.groupBorder)
        .attr('stroke-width', 1);

    // ── Title ──
    lg.append('text')
        .attr('x', padX).attr('y', titleH - 4)
        .attr('font-family', 'Segoe UI, Roboto, sans-serif')
        .attr('font-size', '10px').attr('font-weight', '700')
        .attr('fill', T.groupTitle)
        .text(_t('web.sld.legend'));

    var curY = titleH + padY;

    // ── Helper: section header ──
    function _sectionHeader(label) {
        lg.append('text')
            .attr('x', padX).attr('y', curY + 12)
            .attr('font-family', 'Segoe UI, Roboto, sans-serif')
            .attr('font-size', '8px').attr('font-weight', '700')
            .attr('fill', T.groupTitle).attr('opacity', 0.6)
            .attr('text-transform', 'uppercase')
            .text(label);
        curY += rowH;
    }

    // ── Section: Equipment ──
    if (hasEquip) {
        _sectionHeader(_t('web.sld.legend_equipment'));
        equipTypes.forEach(function(et) {
            var symCx = padX + symColW / 2;
            var symCy = curY + rowH / 2;
            var symSize = 16;

            // Draw miniature symbol
            var symG = lg.append('g')
                .attr('transform', 'translate(' + symCx + ',' + symCy + ')');
            var symFn = sldSymbols[et.sym];
            if (symFn) {
                symFn(symG, symSize, et.color, 'down');
            } else {
                symG.append('circle').attr('r', symSize / 2 - 1)
                    .attr('fill', '#fff').attr('stroke', et.color).attr('stroke-width', 1.5);
            }

            // Label
            lg.append('text')
                .attr('x', padX + symColW + 4).attr('y', symCy + 3)
                .attr('font-family', 'Segoe UI, Roboto, sans-serif')
                .attr('font-size', '9px')
                .attr('fill', T.labelText)
                .text(_equipLabel(et.sym));

            curY += rowH;
        });
    }

    // ── Section: Connections ──
    if (hasEdges) {
        _sectionHeader(_t('web.sld.legend_connections'));
        edgeTypes.forEach(function(et) {
            var spec = _edgeSpecs[et.type] || _edgeSpecs['transmission'];
            var lx1 = padX + 2;
            var lx2 = padX + symColW - 2;
            var lcy = curY + rowH / 2;

            // Line sample
            lg.append('line')
                .attr('x1', lx1).attr('y1', lcy)
                .attr('x2', lx2).attr('y2', lcy)
                .attr('stroke', et.color)
                .attr('stroke-width', spec.sw)
                .attr('stroke-dasharray', spec.dash)
                .attr('stroke-linecap', 'round');

            // Mini IEC symbol on the line
            var midX = (lx1 + lx2) / 2;
            if (spec.sym === 'trafo') {
                var mr = 5;
                lg.append('circle').attr('cx', midX - 3).attr('cy', lcy).attr('r', mr)
                    .attr('fill', T.bg).attr('stroke', et.color).attr('stroke-width', 1.5);
                lg.append('circle').attr('cx', midX + 3).attr('cy', lcy).attr('r', mr)
                    .attr('fill', T.bg).attr('stroke', et.color).attr('stroke-width', 1.5);
            } else if (spec.sym === 'conv') {
                var cs = 5;
                lg.append('rect')
                    .attr('x', midX - cs).attr('y', lcy - cs)
                    .attr('width', cs * 2).attr('height', cs * 2).attr('rx', 1)
                    .attr('fill', T.bg).attr('stroke', et.color).attr('stroke-width', 1.2);
            }

            // Label
            lg.append('text')
                .attr('x', padX + symColW + 4).attr('y', lcy + 3)
                .attr('font-family', 'Segoe UI, Roboto, sans-serif')
                .attr('font-size', '9px')
                .attr('fill', T.labelText)
                .text(_edgeLabel(et.type));

            curY += rowH;
        });
    }

    // ── Section: Voltage Levels ──
    if (hasVolts) {
        _sectionHeader(_t('web.sld.legend_voltage_levels'));
        voltages.forEach(function(v) {
            var lx1 = padX + 4;
            var lx2 = padX + symColW - 4;
            var lcy = curY + rowH / 2;

            // Thick colored swatch (bus-bar style)
            lg.append('line')
                .attr('x1', lx1).attr('y1', lcy)
                .attr('x2', lx2).attr('y2', lcy)
                .attr('stroke', v.color)
                .attr('stroke-width', 4)
                .attr('stroke-linecap', 'round');

            // Label
            lg.append('text')
                .attr('x', padX + symColW + 4).attr('y', lcy + 3)
                .attr('font-family', 'Segoe UI, Roboto, sans-serif')
                .attr('font-size', '9px').attr('font-weight', '600')
                .attr('fill', v.color)
                .text(v.kv + ' kV');

            curY += rowH;
        });
    }

    // Store legend bounds for positioning other panels below
    _legendBounds = { x: lx, y: ly, w: legendW, h: legendH };
}


// ══════════════════════════════════════════════════════════════════
// IEC Symbol Library
// ══════════════════════════════════════════════════════════════════

var sldSymbols = {

    'gen-renewable': function(g, s, color) {
        var r = s / 2 - 2;
        g.append('circle').attr('class', 'symbol').attr('r', r)
            .attr('fill', '#fff').attr('stroke', color).attr('stroke-width', 2.5);
        g.append('text').attr('text-anchor', 'middle').attr('dominant-baseline', 'central')
            .attr('font-family', 'Arial,sans-serif').attr('font-weight', '700')
            .attr('font-size', s * 0.42).attr('fill', color).text('G');
        var w2 = r * 0.45;
        g.append('path')
            .attr('d', 'M' + (-w2) + ',' + (r * 0.55) +
                ' Q' + (-w2 / 2) + ',' + (r * 0.3) + ' 0,' + (r * 0.55) +
                ' Q' + (w2 / 2) + ',' + (r * 0.8) + ' ' + w2 + ',' + (r * 0.55))
            .attr('fill', 'none').attr('stroke', color).attr('stroke-width', 1.2).attr('opacity', 0.45);
    },

    'gen-nonrenewable': function(g, s, color) {
        var r = s / 2 - 2;
        g.append('circle').attr('class', 'symbol').attr('r', r)
            .attr('fill', '#fff').attr('stroke', color).attr('stroke-width', 2.5);
        g.append('text').attr('text-anchor', 'middle').attr('dominant-baseline', 'central')
            .attr('font-family', 'Arial,sans-serif').attr('font-weight', '700')
            .attr('font-size', s * 0.42).attr('fill', color).text('G');
    },

    'battery': function(g, s, color) {
        var r = s / 2 - 2;
        var lw = s * 0.32, sw = s * 0.18, gap = s * 0.07;
        g.append('circle').attr('class', 'symbol').attr('r', r)
            .attr('fill', '#fff').attr('stroke', color).attr('stroke-width', 2.5);
        g.append('line').attr('x1', -r * 0.6).attr('y1', 0).attr('x2', -gap).attr('y2', 0)
            .attr('stroke', color).attr('stroke-width', 1.5);
        g.append('line').attr('x1', gap).attr('y1', 0).attr('x2', r * 0.6).attr('y2', 0)
            .attr('stroke', color).attr('stroke-width', 1.5);
        g.append('line').attr('x1', -gap).attr('y1', -lw).attr('x2', -gap).attr('y2', lw)
            .attr('stroke', color).attr('stroke-width', 3);
        g.append('line').attr('x1', gap).attr('y1', -sw).attr('x2', gap).attr('y2', sw)
            .attr('stroke', color).attr('stroke-width', 3);
    },

    'transformer': function(g, s, color) {
        var r = s * 0.26, off = s * 0.14;
        g.append('circle').attr('class', 'symbol').attr('cx', -off).attr('r', r)
            .attr('fill', '#fff').attr('stroke', color).attr('stroke-width', 2.5);
        g.append('circle').attr('class', 'symbol').attr('cx', off).attr('r', r)
            .attr('fill', '#fff').attr('stroke', color).attr('stroke-width', 2.5);
    },

    'load': function(g, s, color, stubDir) {
        // IEC load symbol: tip at top (toward stub/bus), base at bottom (away).
        // Full-size so it connects to the stub like other symbols.
        var r = s / 2 - 2;       // same radius as generator circles
        var w2 = r * 0.65;       // half-width of base

        // Default: tip at top (-r), base at bottom (+r)  → for horizontal bus
        // For vertical bus (stub from left): rotate 90° CW → tip faces left
        var rotation = (stubDir === 'right') ? 90 : 0;
        var triG = g.append('g');
        if (rotation !== 0) triG.attr('transform', 'rotate(' + rotation + ')');

        // Base line at bottom (away from bus)
        triG.append('line')
            .attr('x1', -w2).attr('y1', r)
            .attr('x2', w2).attr('y2', r)
            .attr('stroke', color).attr('stroke-width', 2.5);

        // Filled triangle: tip at top (-r), base at bottom (+r)
        triG.append('polygon').attr('class', 'symbol')
            .attr('points', '0,' + (-r) + ' ' + (-w2) + ',' + r + ' ' + w2 + ',' + r)
            .attr('fill', color).attr('opacity', 0.8);
    },

    'electrolyzer': function(g, s, color) {
        var r = s / 2 - 2;
        g.append('circle').attr('class', 'symbol').attr('r', r)
            .attr('fill', '#fff').attr('stroke', color).attr('stroke-width', 2.5);
        g.append('text').attr('text-anchor', 'middle').attr('y', -s * 0.04)
            .attr('dominant-baseline', 'central')
            .attr('font-family', 'Arial,sans-serif').attr('font-weight', '700')
            .attr('font-size', s * 0.30).attr('fill', color).text('H');
        g.append('text').attr('x', s * 0.14).attr('y', s * 0.12)
            .attr('text-anchor', 'middle').attr('dominant-baseline', 'central')
            .attr('font-family', 'Arial,sans-serif').attr('font-weight', '700')
            .attr('font-size', s * 0.18).attr('fill', color).text('2');
    },

    'acdc-converter': function(g, s, color) {
        var h = s / 2 - 2;
        g.append('rect').attr('class', 'symbol').attr('x', -h).attr('y', -h)
            .attr('width', h * 2).attr('height', h * 2).attr('rx', 3)
            .attr('fill', '#fff').attr('stroke', color).attr('stroke-width', 2.5);
        g.append('line').attr('x1', -h).attr('y1', h).attr('x2', h).attr('y2', -h)
            .attr('stroke', color).attr('stroke-width', 1.2);
        g.append('text').attr('x', -h * 0.38).attr('y', -h * 0.22)
            .attr('text-anchor', 'middle').attr('dominant-baseline', 'central')
            .attr('font-size', s * 0.32).attr('font-weight', '700').attr('fill', color).text('~');
        g.append('text').attr('x', h * 0.38).attr('y', h * 0.28)
            .attr('text-anchor', 'middle').attr('dominant-baseline', 'central')
            .attr('font-size', s * 0.26).attr('font-weight', '700').attr('fill', color).text('=');
    },

    'freq-converter': function(g, s, color) {
        var h = s / 2 - 2;
        g.append('rect').attr('class', 'symbol').attr('x', -h).attr('y', -h)
            .attr('width', h * 2).attr('height', h * 2).attr('rx', 3)
            .attr('fill', '#fff').attr('stroke', color).attr('stroke-width', 2.5);
        g.append('text').attr('text-anchor', 'middle').attr('dominant-baseline', 'central')
            .attr('font-family', 'Arial,sans-serif').attr('font-weight', '700')
            .attr('font-size', s * 0.32).attr('fill', color).text('Hz');
    }
};


// ══════════════════════════════════════════════════════════════════
// Selection
// ══════════════════════════════════════════════════════════════════

function _selectElement(type, id, gElem) {
    clearSelection();
    selectedKey = type + ':' + id;
    gElem.classed('selected', true);
    gElem.selectAll('.symbol, .bus-bar-line, .bus-bar-rect, .edge-path')
        .attr('filter', 'drop-shadow(0 0 6px ' + T.selGlow + ')');
    if (sldBridge) sldBridge.on_element_selected(type, id);
}

function clearSelection() {
    if (selectedKey && elementRegistry[selectedKey]) {
        var e = elementRegistry[selectedKey];
        e.group.classed('selected', false);
        e.group.selectAll('.symbol, .bus-bar-line, .bus-bar-rect, .edge-path').attr('filter', null);
    }
    selectedKey = null;
}

/** Select an element and, when it is outside the view, centre the view
 *  on it at the same zoom (a new substation, drawn anywhere). */
function revealElement(type, id) {
    highlightElement(type, id);
    var bl = type === 'bus' ? busLayout['bus_' + id] : null;
    if (!bl || !svg) return;
    var cx = bl.x + bl.w / 2, cy = bl.y + bl.h / 2;
    var t = d3.zoomTransform(svg.node()), p = t.apply([cx, cy]);
    var cw = svg.node().clientWidth, ch = svg.node().clientHeight;
    if (p[0] < 0 || p[1] < 0 || p[0] > cw || p[1] > ch) {
        svg.call(zoomBehavior.translateTo, cx, cy);
    }
}

function highlightElement(type, id) {
    clearSelection();
    var key = type + ':' + id;
    // Not in the open substation: show it in the whole system.
    if (_site && !elementRegistry[key]) closeSite();
    var e = elementRegistry[key];
    if (e) {
        selectedKey = key;
        e.group.classed('selected', true);
        e.group.selectAll('.symbol, .bus-bar-line, .bus-bar-rect, .edge-path')
            .attr('filter', 'drop-shadow(0 0 6px ' + T.selGlow + ')');
    }
}


// ══════════════════════════════════════════════════════════════════
// Zoom / Fit — infinite canvas, diagram fills the panel
// ══════════════════════════════════════════════════════════════════

/**
 * Compute diagram bounding box and draw an "infinite" dot grid.
 * The solid background + grid rects are very large so there are
 * never visible edges when zooming/panning.
 */
function _updateDiagramBounds(gGrid) {
    gGrid.selectAll('*').remove();
    var bb = rootGroup.node().getBBox();
    if (bb.width === 0 || bb.height === 0) {
        diagramBounds = { x: 0, y: 0, w: 100, h: 100 };
    } else {
        var pad = 60;
        diagramBounds = {
            x: bb.x - pad,
            y: bb.y - pad,
            w: bb.width + 2 * pad,
            h: bb.height + 2 * pad,
        };
    }

    // Background provided by CSS (html, body, svg all have background: #FFFFFF)

    // Permissive initial constraints — fitView() tightens scaleExtent dynamically
    zoomBehavior
        .scaleExtent([0.05, 5])
        .translateExtent([
            [diagramBounds.x - 50, diagramBounds.y - 50],
            [diagramBounds.x + diagramBounds.w + 50, diagramBounds.y + diagramBounds.h + 50],
        ]);
    svg.call(zoomBehavior);
    svg.on('dblclick.zoom', null);   // double-click is handled by _onDoubleClick
}

/**
 * Zoom/pan so the full diagram fills the panel with padding.
 * Also updates scaleExtent so the user cannot zoom out past
 * the fit-to-diagram level.
 */
function fitView(animate) {
    if (!rootGroup || !svg || !diagramBounds) return;
    var db = diagramBounds;
    if (db.w === 0 || db.h === 0) return;

    var cw = svg.node().clientWidth;
    var ch = svg.node().clientHeight;
    // Abort if container has no dimensions yet (Qt paint pending)
    if (!cw || !ch || cw < 10 || ch < 10) return;
    var sc = Math.min(cw / db.w, ch / db.h);

    // Clamp zoom-out to this fit scale (diagram always fills panel)
    zoomBehavior.scaleExtent([Math.max(0.001, sc), 5]);

    var tx = (cw - db.w * sc) / 2 - db.x * sc;
    var ty = (ch - db.h * sc) / 2 - db.y * sc;

    var transform = d3.zoomIdentity.translate(tx, ty).scale(sc);
    if (animate === false) {
        svg.call(zoomBehavior.transform, transform);
    } else {
        svg.transition().duration(350).call(zoomBehavior.transform, transform);
    }
    // Container dimensions are valid here — (re)draw the minimap now.
    _drawMinimap();
}


// ══════════════════════════════════════════════════════════════════
// Substation drill-down
// ══════════════════════════════════════════════════════════════════
//
// Double-clicking a substation frame opens it on its own: its buses,
// equipment and internal transformers at full size, and every line to
// another substation cut to a short straight stub that ends in the far
// substation's name ("→ Name", click to open that one). The breadcrumb
// (top left) or Escape goes back to the whole system, at the zoom it
// was left at. Element ids are unchanged, so selection and the results
// overlays work the same in both views.

var STUB_OUT = 40;              // stub length outside the frame
var STUB_OUT_XFMR = 80;         // room for a transformer symbol on the stub
var _site = null;               // { key, name } of the open substation
var _systemView = null;         // system-view zoom to restore on the way back
var _ctgJson = null;            // last contingency overlay, redrawn on view change

function _groupKey(ng) {
    return ng.siteId != null ? 'site:' + ng.siteId : 'node:' + ng.nodeId;
}

function _sectionPoints(sections) {
    var pts = [];
    sections.forEach(function(sec) {
        pts.push(sec.startPoint);
        if (sec.bendPoints) sec.bendPoints.forEach(function(bp) { pts.push(bp); });
        pts.push(sec.endPoint);
    });
    return pts;
}

/**
 * Data for one substation: its buses and internal edges, and its lines to
 * other substations marked as stubs with the far substation's name. A far
 * end on an unframed junction (a tap point) is followed through it to the
 * nearest substations behind it; the stub names up to two of them and
 * links to the first.
 */
function _siteData(key) {
    if (!currentData || !currentLayouted) return null;
    var groups = currentData.nodeGroups || [];
    var ng = null, groupOf = {};
    groups.forEach(function(g) {
        if (_groupKey(g) === key) ng = g;
        (g.busIds || []).forEach(function(b) { groupOf[b] = g; });
    });
    if (!ng) return null;
    var inside = {};
    ng.busIds.forEach(function(b) { inside[b] = true; });
    var label = {}, adj = {};
    (currentLayouted.children || []).forEach(function(c) {
        label[c.id] = (c.properties && c.properties.label) || c.id;
    });
    var allEdges = currentLayouted.edges || [];
    allEdges.forEach(function(e) {
        var s = e.sources[0], t = e.targets[0];
        (adj[s] = adj[s] || []).push(t);
        (adj[t] = adj[t] || []).push(s);
    });
    function farEnd(bid) {
        if (groupOf[bid]) return { name: groupOf[bid].name, key: _groupKey(groupOf[bid]) };
        // Unframed junction (a tap point): the nearest substations behind it.
        var seen = {}, level = [bid], found = [];
        seen[bid] = true;
        while (level.length && !found.length) {
            var next = [];
            level.forEach(function(b) {
                (adj[b] || []).forEach(function(n) {
                    if (seen[n] || inside[n]) return;
                    seen[n] = true;
                    if (!groupOf[n]) next.push(n);
                    else if (found.indexOf(groupOf[n]) < 0) found.push(groupOf[n]);
                });
            });
            level = next;
        }
        if (!found.length) return { name: label[bid] || bid, key: null };
        found.sort(function(a, b) { return a.name < b.name ? -1 : a.name > b.name ? 1 : 0; });
        var name = found.slice(0, 2).map(function(g) { return g.name; }).join(' / ');
        if (found.length > 2) name += ' +' + (found.length - 2);
        return { name: name, key: _groupKey(found[0]) };
    }
    var edges = [];
    allEdges.forEach(function(e) {
        var si = !!inside[e.sources[0]], ti = !!inside[e.targets[0]];
        if (si && ti) { edges.push(e); return; }
        if (!si && !ti) return;
        var far = farEnd(si ? e.targets[0] : e.sources[0]);
        var c = {};
        for (var k in e) c[k] = e[k];
        c.fullSections = e.sections || [];
        c.properties = {};
        for (var p in (e.properties || {})) c.properties[p] = e.properties[p];
        c.properties.stubEnd = si ? 'target' : 'source';
        c.properties.stubName = far.name;
        c.properties.stubSite = far.key;
        edges.push(c);
    });
    var elkGraph = {};
    for (var k2 in currentLayouted) elkGraph[k2] = currentLayouted[k2];
    elkGraph.children = (currentLayouted.children || []).filter(function(c) { return inside[c.id]; });
    elkGraph.edges = edges;
    var data = {};
    for (var k3 in currentData) data[k3] = currentData[k3];
    data.elkGraph = elkGraph;
    data.nodeGroups = [ng];
    data.siteView = true;
    return { data: data, layouted: elkGraph, ng: ng };
}

/** Direction a stub leaves its bar: away from the bar face it starts on. */
function _stubDir(bl, a, seq, busH) {
    if (bl) {
        if (bl.orientation === 90) {
            var cx = bl.x + busH / 2;
            if (Math.abs(a.x - cx) > 0.5) return { x: a.x > cx ? 1 : -1, y: 0 };
        } else {
            var cy = bl.y + busH / 2;
            if (Math.abs(a.y - cy) > 0.5) return { x: 0, y: a.y > cy ? 1 : -1 };
        }
    }
    for (var i = 1; i < seq.length; i++) {
        var dx = seq[i].x - a.x, dy = seq[i].y - a.y;
        if (Math.abs(dx) + Math.abs(dy) > 0.5) {
            return Math.abs(dx) >= Math.abs(dy) ? { x: Math.sign(dx), y: 0 }
                                                : { x: 0, y: Math.sign(dy) };
        }
    }
    return { x: 0, y: -1 };
}

/**
 * Replace each stub edge's route by a straight run from its terminal, out
 * of the bar face it leaves, to STUB_OUT beyond the substation frame. The
 * terminals of one face are spread along the bar, so the stubs run side by
 * side and never cross. Where two stubs are too close for their names to
 * sit side by side, the second one runs on past the first name. The edge
 * keeps its source → target direction.
 */
function _cutStubs(edges, ng, busH, stubLen, eqSize) {
    var fr = ng ? _frameRect(ng, busH, stubLen, eqSize) : null;
    if (!fr) return;
    var sides = {};                 // frame side -> stubs leaving through it
    edges.forEach(function(e) {
        var p = e.properties || {};
        if (!p.stubEnd || !e.fullSections || !e.fullSections.length) return;
        var pts = _sectionPoints(e.fullSections);
        var inSrc = p.stubEnd === 'target';
        var seq = inSrc ? pts : pts.slice().reverse();
        var a = seq[0];
        var d = _stubDir(busLayout[inSrc ? e.sources[0] : e.targets[0]], a, seq, busH);
        var dist = d.x > 0 ? fr.x + fr.w - a.x : d.x < 0 ? a.x - fr.x
                 : d.y > 0 ? fr.y + fr.h - a.y : a.y - fr.y;
        dist = Math.max(dist, 10);
        var isX = p.edgeType === 'transformer';
        var side = d.x + ',' + d.y;
        (sides[side] = sides[side] || []).push({
            e: e, a: a, d: d, inSrc: inSrc, isX: isX, dist: dist,
            reach: isX ? STUB_OUT_XFMR : STUB_OUT,      // beyond the frame
            pos: d.x ? a.y : a.x,                       // position along the side
            text: (p.stubName || '').length * 6 + 16,   // name length, with arrow
        });
    });
    Object.keys(sides).forEach(function(side) {
        var list = sides[side].sort(function(u, v) { return u.pos - v.pos; });
        list.forEach(function(st, i) {
            var prev = list[i - 1];
            if (prev && st.pos - prev.pos < 13 && st.reach < prev.reach + prev.text &&
                prev.reach < st.reach + st.text) {
                st.reach = prev.reach + prev.text + 6;
            }
            var a = st.a, d = st.d, p = st.e.properties;
            var len = st.dist + st.reach;
            var tip = { x: a.x + d.x * len, y: a.y + d.y * len };
            st.e.sections = [st.inSrc ? { startPoint: a, endPoint: tip }
                                      : { startPoint: tip, endPoint: a }];
            p.stubTip = tip;
            p.stubDir = d;
            var m = st.dist + STUB_OUT_XFMR / 2;
            p.stubSymbol = st.isX ? { x: a.x + d.x * m, y: a.y + d.y * m, vertical: d.y !== 0 } : null;
        });
    });
}

/** Far substation's name at the end of a stub; a link when it can be opened. */
function _drawStubEnd(g, stub, color) {
    var tip = stub.stubTip, d = stub.stubDir;
    if (!tip || !d) return;
    var x = tip.x + d.x * 4, y = tip.y + d.y * 4;
    var out = d.x > 0 || d.y < 0;            // text reads away from the bar
    var txt = out ? '→ ' + stub.stubName : stub.stubName + ' ←';
    var t = g.append('text')
        .attr('class', 'stub-end' + (stub.stubSite ? ' stub-link' : ''))
        .attr('x', x).attr('y', y)
        .attr('text-anchor', out ? 'start' : 'end')
        .attr('dominant-baseline', 'central')
        .attr('font-family', 'Segoe UI, Roboto, sans-serif')
        .attr('font-size', '10px').attr('font-weight', '600')
        .attr('fill', T.groupTitle)
        .text(txt);
    var len = txt.length * 6 + 4;
    if (d.y !== 0) {
        t.attr('transform', 'rotate(-90,' + x + ',' + y + ')');
        _addObstacle(x - 7, d.y < 0 ? y - len : y, x + 7, d.y < 0 ? y : y + len);
    } else {
        _addObstacle(d.x > 0 ? x : x - len, y - 7, d.x > 0 ? x + len : x, y + 7);
    }
    if (stub.stubSite) {
        t.on('click', function(event) {
            event.stopPropagation();
            openSite(stub.stubSite);
        });
    }
}

/** Render the open substation, or the whole system. */
function _renderActive() {
    if (_site) {
        var sd = _siteData(_site.key);
        if (sd) {
            _site.name = sd.ng.name;
            render(sd.data, sd.layouted);
            _updateBreadcrumb();
            return;
        }
        _site = null;            // gone after a rebuild
        _systemView = null;
    }
    render(currentData, currentLayouted);
    _updateBreadcrumb();
}

/** Redraw the results overlays on the elements of the current view. */
function _redrawOverlays() {
    if (currentOpsData) _drawOperationalData(currentOpsData);
    if (_ctgJson) updateContingencyData(_ctgJson);
}

/** Open one substation by its group key. Returns false if there is none. */
function openSite(key) {
    var sd = _siteData(key);
    if (!sd) return false;
    if (!_site) _systemView = d3.zoomTransform(svg.node());
    _site = { key: key, name: sd.ng.name };
    clearSelection();
    _hideTooltip();
    render(sd.data, sd.layouted);
    _updateBreadcrumb();
    fitView(false);
    _redrawOverlays();
    return true;
}

/** Back to the whole system, at the zoom it was left at. */
function closeSite() {
    if (!_site) return;
    _site = null;
    clearSelection();
    _hideTooltip();
    render(currentData, currentLayouted);
    _updateBreadcrumb();
    fitView(false);              // sets the zoom limits for the system
    if (_systemView) svg.call(zoomBehavior.transform, _systemView);
    _systemView = null;
    _redrawOverlays();
}

function _updateBreadcrumb() {
    var bc = document.getElementById('sld-breadcrumb');
    if (!bc) return;
    bc.style.display = _site ? 'flex' : 'none';
    if (_site) document.getElementById('sld-bc-site').textContent = _site.name;
}

/** Substation frame under a diagram point (the smallest, if nested). */
function _frameAt(x, y) {
    var hit = null;
    _frames.forEach(function(f) {
        if (f.key && x >= f.x && x <= f.x + f.w && y >= f.y && y <= f.y + f.h &&
            (!hit || f.w * f.h < hit.w * hit.h)) hit = f;
    });
    return hit;
}

function _onDoubleClick(event) {
    if (event.target.closest && event.target.closest('.sld-minimap, .sld-legend')) return;
    var pt = d3.pointer(event, svg.node());
    if (!_site) {
        var f = _frameAt.apply(null, d3.zoomTransform(svg.node()).invert(pt));
        if (f && openSite(f.key)) return;
    }
    svg.transition().duration(250).call(zoomBehavior.scaleBy, 2, pt);
}


// ══════════════════════════════════════════════════════════════════
// Level of detail, viewport culling and overview names
// ══════════════════════════════════════════════════════════════════
//
// A large system has tens of thousands of SVG elements: drawing them all
// at every zoom makes the overview an unreadable smear and panning slow.
//   * Level of detail — a class on the <svg> (CSS rules in sld.html):
//       lod-far  (scale < LOD_FAR):  frames, bars and lines only;
//       lod-mid  (scale < LOD_NEAR): plus equipment symbols, no text;
//       none:                        everything.
//   * Substation names — while the diagram's own text is hidden, the
//     frame names are drawn at a fixed screen size, most important first
//     (highest voltage, then size), skipping any that would overlap.
//   * Culling — elements well outside the viewport get display:none, so
//     the browser neither styles nor paints them.

var LOD_FAR = 0.12;
var LOD_NEAR = 0.55;
var CULL_MARGIN = 0.6;          // of the viewport size, on each side
var _CULL_LAYERS = ['layer-groups', 'layer-edges', 'layer-buses', 'layer-stubs',
                    'layer-equip', 'layer-ops', 'layer-contingency'];
var _lodLevel = '';
var _cullLayers = {};           // layer class -> [{ el, x0, y0, x1, y1, hidden }]
var _cullRegion = null;         // diagram-space box the current culling covers
var _frames = [];               // substation frames: { name, x, y, w, h, prio }
var _namesAt = null;            // transform the name overlay was laid out for
var _viewFrame = null;
var _viewFinal = false;

function _lodFor(k) {
    // An open substation is small and can't be zoomed out past its fit:
    // always at full detail, even when it only fits at a small scale.
    if (_site) return '';
    return k < LOD_FAR ? 'lod-far' : (k < LOD_NEAR ? 'lod-mid' : '');
}

/** Everything shown, no overlay — for drawing, measuring and export. */
function _resetViewState() {
    if (!svg) return;
    svg.classed('lod-far', false).classed('lod-mid', false);
    _lodLevel = '';
    Object.keys(_cullLayers).forEach(function(name) {
        _cullLayers[name].forEach(function(it) {
            if (it.hidden) { it.el.style.display = ''; it.hidden = false; }
        });
    });
    _cullRegion = null;
    svg.selectAll('.sld-names').remove();
    _namesAt = null;
}

function _scheduleViewUpdate(final) {
    if (final) _viewFinal = true;
    if (_viewFrame !== null) return;
    _viewFrame = requestAnimationFrame(function() {
        _viewFrame = null;
        var fin = _viewFinal;
        _viewFinal = false;
        _updateView(fin);
    });
}

function _updateView(final) {
    if (!svg || !diagramBounds) return;
    var t = d3.zoomTransform(svg.node());
    if (!t.k) return;
    var lod = _lodFor(t.k);
    if (lod !== _lodLevel) {
        svg.classed('lod-far', lod === 'lod-far').classed('lod-mid', lod === 'lod-mid');
        _lodLevel = lod;
    }
    _updateCulling(t, final);
    _updateNames(t, final);
}

function _bboxIn(el) {
    var b;
    try { b = el.getBBox(); } catch (e) { return null; }
    if (!b || (b.width === 0 && b.height === 0)) return null;
    var x0 = b.x, y0 = b.y, x1 = b.x + b.width, y1 = b.y + b.height;
    var tl = el.transform && el.transform.baseVal;
    if (tl && tl.numberOfItems) {
        var m = tl.consolidate().matrix;
        var xs = [m.a * x0 + m.c * y0 + m.e, m.a * x1 + m.c * y0 + m.e,
                  m.a * x0 + m.c * y1 + m.e, m.a * x1 + m.c * y1 + m.e];
        var ys = [m.b * x0 + m.d * y0 + m.f, m.b * x1 + m.d * y0 + m.f,
                  m.b * x0 + m.d * y1 + m.f, m.b * x1 + m.d * y1 + m.f];
        x0 = Math.min.apply(null, xs); x1 = Math.max.apply(null, xs);
        y0 = Math.min.apply(null, ys); y1 = Math.max.apply(null, ys);
    }
    return { x0: x0, y0: y0, x1: x1, y1: y1 };
}

/** Bounding boxes of a layer's top-level elements (measured fully shown). */
function _indexCullLayer(name) {
    if (!rootGroup) return;
    var old = _cullLayers[name] || [];
    old.forEach(function(it) { if (it.hidden) it.el.style.display = ''; });
    var lodWas = _lodLevel;
    if (lodWas) svg.classed(lodWas, false);     // CSS-hidden elements measure as empty
    var items = [];
    rootGroup.selectAll('.' + name).each(function() {
        var kids = this.children;
        for (var i = 0; i < kids.length; i++) {
            var b = _bboxIn(kids[i]);
            if (b) { b.el = kids[i]; b.hidden = false; items.push(b); }
        }
    });
    if (lodWas) svg.classed(lodWas, true);
    _cullLayers[name] = items;
    _cullRegion = null;                          // force a re-cull
}

function _buildCullIndex() {
    _cullLayers = {};
    _CULL_LAYERS.forEach(_indexCullLayer);
}

function _updateCulling(t, final) {
    var cw = svg.node().clientWidth, ch = svg.node().clientHeight;
    if (!cw || !ch) return;
    var vx0 = -t.x / t.k, vy0 = -t.y / t.k;
    var vw = cw / t.k, vh = ch / t.k;
    // Still inside the region culled last time (with half the margin to
    // spare) and at a similar scale: nothing to do.
    var r = _cullRegion;
    if (r && !final && Math.abs(r.k - t.k) / r.k < 0.25
            && vx0 >= r.x0 + r.mx / 2 && vy0 >= r.y0 + r.my / 2
            && vx0 + vw <= r.x1 - r.mx / 2 && vy0 + vh <= r.y1 - r.my / 2) {
        return;
    }
    var mx = vw * CULL_MARGIN, my = vh * CULL_MARGIN;
    var x0 = vx0 - mx, y0 = vy0 - my, x1 = vx0 + vw + mx, y1 = vy0 + vh + my;
    _cullRegion = { x0: x0, y0: y0, x1: x1, y1: y1, mx: mx, my: my, k: t.k };
    Object.keys(_cullLayers).forEach(function(name) {
        var items = _cullLayers[name];
        for (var i = 0; i < items.length; i++) {
            var it = items[i];
            var out = it.x1 < x0 || it.x0 > x1 || it.y1 < y0 || it.y0 > y1;
            if (out !== it.hidden) {
                it.el.style.display = out ? 'none' : '';
                it.hidden = out;
            }
        }
    });
}

/** Substation names at a fixed screen size while the diagram text is hidden. */
function _updateNames(t, final) {
    var g = svg.select('.sld-names');
    if (t.k >= LOD_NEAR || !_frames.length || _site) {
        g.remove();
        _namesAt = null;
        return;
    }
    if (g.empty()) {
        var before = svg.select('.sld-legend').node() ? '.sld-legend'
                   : (svg.select('.sld-minimap').node() ? '.sld-minimap' : null);
        g = before ? svg.insert('g', before) : svg.append('g');
        g.attr('class', 'sld-names').attr('pointer-events', 'none');
    }
    // Panning at the same scale: move the laid-out names along; lay them
    // out again once the gesture ends (new frames may have come in view).
    if (_namesAt && _namesAt.k === t.k && !final) {
        g.attr('transform', 'translate(' + (t.x - _namesAt.x) + ',' + (t.y - _namesAt.y) + ')');
        return;
    }
    _namesAt = { k: t.k, x: t.x, y: t.y };
    g.attr('transform', null);
    var cw = svg.node().clientWidth, ch = svg.node().clientHeight;
    var fs = 11, lh = 14, placed = [], out = [];
    for (var i = 0; i < _frames.length; i++) {
        var f = _frames[i];
        if (!f.name) continue;
        var sx = f.x * t.k + t.x, sy = f.y * t.k + t.y;
        var sw = f.w * t.k, sh = f.h * t.k;
        if (sx > cw || sy > ch || sx + sw < 0 || sy + sh < 0) continue;
        var tw = f.name.length * fs * 0.58 + 4;
        // Inside the frame's top-left corner when it is big enough on
        // screen, else just above it.
        var inside = sw > tw + 8 && sh > lh * 2;
        var x = sx + (inside ? 6 : 0), y = inside ? sy + lh : sy - 3;
        var bx0 = x - 6, by0 = y - lh, bx1 = x + tw + 6, by1 = y + 6;
        if (bx1 < 0 || bx0 > cw || by1 < 0 || by0 > ch) continue;
        var clash = false;
        for (var j = 0; j < placed.length; j++) {
            var p = placed[j];
            if (bx0 < p[2] && p[0] < bx1 && by0 < p[3] && p[1] < by1) { clash = true; break; }
        }
        if (clash) continue;
        placed.push([bx0, by0, bx1, by1]);
        out.push({ key: f.name + '|' + i, x: x, y: y, name: f.name });
    }
    g.selectAll('text').data(out, function(d) { return d.key; })
        .join(function(enter) {
            return enter.append('text')
                .attr('font-family', 'Segoe UI, Roboto, sans-serif')
                .attr('font-size', fs + 'px').attr('font-weight', '700')
                .attr('fill', T.groupTitle)
                .attr('stroke', T.bg).attr('stroke-width', 3)
                .attr('stroke-linejoin', 'round').attr('paint-order', 'stroke')
                .text(function(d) { return d.name; });
        })
        .attr('x', function(d) { return d.x; })
        .attr('y', function(d) { return d.y; });
}


// ══════════════════════════════════════════════════════════════════
// Navigation minimap — fixed overview (bottom-left) so the user does not
// get lost when zoomed into a large system. Shows a scaled-down diagram
// (busbars + lines) with a draggable viewport rectangle.
// ══════════════════════════════════════════════════════════════════

/** Draw / redraw the minimap overview. No-op for small diagrams. */
function _drawMinimap() {
    if (!svg) return;
    svg.select('.sld-minimap').remove();
    _minimapBox = null;
    if (!diagramBounds || !rootGroup) return;
    // Only worth showing for systems big enough to get lost in.
    if (_site || Object.keys(busLayout).length < 12) return;

    var db = diagramBounds;
    if (db.w <= 0 || db.h <= 0) return;
    var cw = svg.node().clientWidth;
    var ch = svg.node().clientHeight;
    if (!cw || !ch || cw < 10 || ch < 10) return;   // dims not ready; fitView redraws

    // The panel size scales with the window so it never overgrows a small
    // viewport (and overlaps the SLD): the height is a fraction of the window
    // height, capped to keep a consistent size on large screens; the width
    // varies with the diagram aspect, also a capped fraction of the window.
    var FIXED_H = Math.max(50, Math.min(110, ch * 0.13));
    var maxW = Math.min(260, cw * 0.28);
    var ms = Math.min(maxW / db.w, FIXED_H / db.h);
    var contentW = db.w * ms, contentH = db.h * ms;
    var mmW = contentW;                   // panel width varies with the diagram
    var mmH = FIXED_H;                     // panel height is fixed
    var contentYoff = (mmH - contentH) / 2;   // centre content in the fixed box
    var pad = 8;
    var ox = 12;
    var oy = ch - mmH - 2 * pad - 12;     // bottom-left corner
    _minimapBox = { ox: ox, oy: oy, ms: ms, mmW: mmW, mmH: mmH,
                    contentYoff: contentYoff, contentH: contentH, pad: pad };

    var mm = svg.append('g').attr('class', 'sld-minimap')
        .attr('transform', 'translate(' + ox + ',' + oy + ')')
        .style('cursor', 'crosshair');

    // Soft drop shadow + panel background. Use fill + fill-opacity (valid SVG)
    // rather than rgba() so it renders consistently in every SVG context.
    mm.append('rect')
        .attr('x', -pad - 1).attr('y', -pad - 1)
        .attr('width', mmW + 2 * pad + 2).attr('height', mmH + 2 * pad + 2)
        .attr('rx', 6).attr('fill', '#000000').attr('fill-opacity', 0.04);
    mm.append('rect')
        .attr('x', -pad).attr('y', -pad)
        .attr('width', mmW + 2 * pad).attr('height', mmH + 2 * pad)
        .attr('rx', 6).attr('fill', '#FFFFFF').attr('fill-opacity', 0.92)
        .attr('stroke', T.groupBorder).attr('stroke-width', 1);

    // Scaled diagram content (lines first, then bars on top), centred
    // vertically inside the fixed-height panel.
    var content = mm.append('g')
        .attr('transform', 'translate(0,' + contentYoff + ')');
    // One path per colour (lines, then bars): a large system has thousands
    // of lines, and the minimap only needs their shape.
    var edgeD = {}, barD = {};
    var edges = (currentLayouted && currentLayouted.edges) || [];
    edges.forEach(function(e) {
        var col = (e.properties && e.properties.color) || T.edgeLine;
        (e.sections || []).forEach(function(sec) {
            var pts = [sec.startPoint];
            if (sec.bendPoints) sec.bendPoints.forEach(function(b) { pts.push(b); });
            pts.push(sec.endPoint);
            var d = '';
            pts.forEach(function(p, i) {
                d += (i ? 'L' : 'M') + ((p.x - db.x) * ms).toFixed(1) + ',' +
                     ((p.y - db.y) * ms).toFixed(1);
            });
            edgeD[col] = (edgeD[col] || '') + d;
        });
    });
    Object.keys(busLayout).forEach(function(bid) {
        var bl = busLayout[bid];
        var isVert = bl.orientation === 90;
        var x = (bl.x - db.x) * ms, y = (bl.y - db.y) * ms;
        var w = isVert ? 1.5 : Math.max(1, bl.barLen * ms);
        var h = isVert ? Math.max(1, bl.barLen * ms) : 1.5;
        var col = bl.color || '#333';
        barD[col] = (barD[col] || '') + 'M' + x.toFixed(1) + ',' + y.toFixed(1) +
            'h' + w.toFixed(1) + 'v' + h.toFixed(1) + 'h' + (-w).toFixed(1) + 'Z';
    });
    Object.keys(edgeD).forEach(function(col) {
        content.append('path').attr('d', edgeD[col]).attr('fill', 'none')
            .attr('stroke', col).attr('stroke-width', 0.5).attr('opacity', 0.45);
    });
    Object.keys(barD).forEach(function(col) {
        content.append('path').attr('d', barD[col]).attr('fill', col);
    });

    // Viewport rectangle (updated on every zoom/pan).
    mm.append('rect').attr('class', 'sld-minimap-view')
        .attr('fill', '#3A7BFF').attr('fill-opacity', 0.14)
        .attr('stroke', '#3A7BFF').attr('stroke-width', 1.2)
        .attr('pointer-events', 'none');

    // Transparent hit layer: click or drag anywhere to recentre the main view.
    var hit = mm.append('rect')
        .attr('x', -pad).attr('y', -pad)
        .attr('width', mmW + 2 * pad).attr('height', mmH + 2 * pad)
        .attr('fill', 'transparent');

    function _panFromEvent(event) {
        var c = d3.pointer(event, content.node());
        var dx = c[0] / ms + db.x, dy = c[1] / ms + db.y;
        var t = d3.zoomTransform(svg.node());
        var k = t.k;
        var w2 = svg.node().clientWidth, h2 = svg.node().clientHeight;
        var nt = d3.zoomIdentity.translate(w2 / 2 - k * dx, h2 / 2 - k * dy).scale(k);
        svg.call(zoomBehavior.transform, nt);
    }
    hit.call(d3.drag().on('start', _panFromEvent).on('drag', _panFromEvent));
    hit.on('click', function(event) { event.stopPropagation(); _panFromEvent(event); });
    hit.on('wheel', function(event) { event.stopPropagation(); });

    _updateMinimapViewport();
}

/** Move the minimap's viewport rectangle to match the current zoom/pan. */
function _updateMinimapViewport() {
    if (!_minimapBox || !svg || !diagramBounds) return;
    var vr = svg.select('.sld-minimap-view');
    if (vr.empty()) return;
    var t = d3.zoomTransform(svg.node());
    if (!t.k) return;
    var cw = svg.node().clientWidth, ch = svg.node().clientHeight;
    var db = diagramBounds, ms = _minimapBox.ms, mmW = _minimapBox.mmW;
    var top = _minimapBox.contentYoff, bot = top + _minimapBox.contentH;
    var vx = ((-t.x) / t.k - db.x) * ms;
    var vy = ((-t.y) / t.k - db.y) * ms + top;   // content is offset within the panel
    var vw = (cw / t.k) * ms, vh = (ch / t.k) * ms;
    var x2 = Math.min(mmW, vx + vw), y2 = Math.min(bot, vy + vh);
    vx = Math.max(0, vx); vy = Math.max(top, vy);
    vr.attr('x', vx).attr('y', vy)
        .attr('width', Math.max(2, x2 - vx)).attr('height', Math.max(2, y2 - vy));
}


// ══════════════════════════════════════════════════════════════════
// Labels / Theme
// ══════════════════════════════════════════════════════════════════

function toggleLabels(show) {
    labelsVisible = show;
    _rerenderKeepingView();
}

/** Redraw the current view (system or substation) at the same zoom. */
function _rerenderKeepingView() {
    if (!currentData || !currentLayouted) return;
    var t = d3.zoomTransform(svg.node());
    _renderActive();
    fitView(false);              // zoom limits for the redrawn diagram
    svg.call(zoomBehavior.transform, t);
    _redrawOverlays();
}

function updateTheme(json) {
    try {
        var c = JSON.parse(json);
        for (var k in c) if (T.hasOwnProperty(k)) T[k] = c[k];
        document.body.style.background = T.bg;
        _rerenderKeepingView();
    } catch(e) {}
}

/** Language changed (web_i18n): the diagram's own text is data (names,
 *  ratings), except the equipment labels that carry a ``labelKey``; those,
 *  the legend and the results overlays are redrawn in the new language.
 *  Static HTML is refilled by _applyI18n. The N-1 badge text comes from
 *  Python, which re-runs the selected contingency. */
window.onEsfexLanguageChanged = function() {
    _setHint(_hintKey);
    if (!svg || !currentData || !currentLayouted) return;
    // Equipment whose label is a translated text (loads) carries its key.
    var relabeled = false;
    var be = currentData.busEquipment || {};
    Object.keys(be).forEach(function(bid) {
        (be[bid] || []).forEach(function(eq) {
            if (eq.labelKey) {
                eq.label = _t(eq.labelKey, eq.labelParams);
                relabeled = true;
            }
        });
    });
    if (relabeled) _rerenderKeepingView();
    var sd = _site ? _siteData(_site.key) : null;
    _drawLegend(sd ? sd.data : currentData);
    _redrawOverlays();
};


// ══════════════════════════════════════════════════════════════════
// Helpers
// ══════════════════════════════════════════════════════════════════

function _clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }


// ══════════════════════════════════════════════════════════════════
// Global obstacle registry for label collision avoidance
// ══════════════════════════════════════════════════════════════════

// Spatial grid for fast obstacle collision queries
var _obstacleGrid = {};   // "gx,gy" → [{x1,y1,x2,y2}, ...]
var _GRID_SIZE = 100;     // pixels per cell

/** Register an axis-aligned rectangle as an obstacle. */
function _addObstacle(x1, y1, x2, y2, owner) {
    var ob = {
        x1: Math.min(x1, x2), y1: Math.min(y1, y2),
        x2: Math.max(x1, x2), y2: Math.max(y1, y2),
        owner: owner   // optional tag so an element's own label can ignore it
    };
    var gx0 = Math.floor(ob.x1 / _GRID_SIZE);
    var gy0 = Math.floor(ob.y1 / _GRID_SIZE);
    var gx1 = Math.floor(ob.x2 / _GRID_SIZE);
    var gy1 = Math.floor(ob.y2 / _GRID_SIZE);
    for (var gx = gx0; gx <= gx1; gx++) {
        for (var gy = gy0; gy <= gy1; gy++) {
            var k = gx + ',' + gy;
            if (!_obstacleGrid[k]) _obstacleGrid[k] = [];
            _obstacleGrid[k].push(ob);
        }
    }
}

/** Register edge path segments as thin obstacle boxes (tagged with owner). */
function _addEdgeObstacles(sections, owner) {
    var pad = 5;
    sections.forEach(function(sec) {
        var pts = [sec.startPoint];
        if (sec.bendPoints) sec.bendPoints.forEach(function(bp) { pts.push(bp); });
        pts.push(sec.endPoint);
        for (var i = 1; i < pts.length; i++) {
            _addObstacle(
                Math.min(pts[i-1].x, pts[i].x) - pad,
                Math.min(pts[i-1].y, pts[i].y) - pad,
                Math.max(pts[i-1].x, pts[i].x) + pad,
                Math.max(pts[i-1].y, pts[i].y) + pad,
                owner
            );
        }
    });
}

/** Register a bus bar (both orientations) as obstacle, with the voltage
 *  and name labels above a horizontal bar. */
function _addBusObstacle(bl, busH) {
    var isVert = bl.orientation === 90;
    var barLen = bl.barLen;
    if (isVert) {
        _addObstacle(bl.x - 2, bl.y - 2, bl.x + busH + 2, bl.y + barLen + 2);
    } else {
        _addObstacle(bl.x - 2, bl.y - 2, bl.x + barLen + 2, bl.y + busH + 2);
        if (!labelsVisible) return;
        if (bl.voltageKv) {
            _addObstacle(bl.x + 4, bl.y - 16,
                         bl.x + 4 + _textWidth(bl.voltageKv + ' kV', 10, true), bl.y - 3);
        }
        var name = bl.junction ? '' : _fitBusName(bl);
        if (name) {
            _addObstacle(bl.x + barLen - 4 - _textWidth(name, 9), bl.y - 15,
                         bl.x + barLen - 4, bl.y - 3);
        }
    }
}

/** Rough on-screen width of a label (wide glyphs for CJK). Text hidden by
 *  the level of detail has no measurable length, so this is estimated. */
function _textWidth(str, px, bold) {
    var w = 0;
    for (var i = 0; i < str.length; i++) {
        var c = str.charCodeAt(i);
        w += c >= 0x2E80 ? 1.0 : (c === 32 ? 0.3 : 0.56);
    }
    return w * px * (bold ? 1.08 : 1);
}

/** The bus name shortened with an ellipsis to fit beside its voltage label
 *  above the bar (the full name stays in the tooltip). */
function _fitBusName(bl) {
    var name = String(bl.label || '');
    var room = bl.barLen - 8 - (bl.voltageKv ? _textWidth(bl.voltageKv + ' kV', 10, true) + 10 : 0);
    if (_textWidth(name, 9) <= room) return name;
    while (name.length > 1 && _textWidth(name + '\u2026', 9) > room) name = name.slice(0, -1);
    return name.length > 1 ? name.replace(/\s+$/, '') + '\u2026' : '';
}

/** Check whether a rectangle overlaps ANY registered obstacle (spatial grid).
 *  Obstacles tagged with ``ignoreOwner`` are skipped, so an element's own
 *  geometry doesn't block its own label. */
function _overlapsAny(lx1, ly1, lx2, ly2, margin, ignoreOwner) {
    var m = margin || 0;
    var gx0 = Math.floor((lx1 - m) / _GRID_SIZE);
    var gy0 = Math.floor((ly1 - m) / _GRID_SIZE);
    var gx1 = Math.floor((lx2 + m) / _GRID_SIZE);
    var gy1 = Math.floor((ly2 + m) / _GRID_SIZE);
    for (var gx = gx0; gx <= gx1; gx++) {
        for (var gy = gy0; gy <= gy1; gy++) {
            var cell = _obstacleGrid[gx + ',' + gy];
            if (!cell) continue;
            for (var i = 0; i < cell.length; i++) {
                var o = cell[i];
                if (ignoreOwner != null && o.owner === ignoreOwner) continue;
                if (lx2 + m > o.x1 && lx1 - m < o.x2 &&
                    ly2 + m > o.y1 && ly1 - m < o.y2) {
                    return true;
                }
            }
        }
    }
    return false;
}

/**
 * Find the best non-overlapping position for a label.
 * Tries the preferred position first, then several offsets.
 * Registers the placed label as an obstacle for subsequent labels.
 */
function _placeLabel(prefX, prefY, w, h, ignoreOwner) {
    var margin = 2;
    var hw = w / 2, hh = h / 2;

    // Try preferred position
    if (!_overlapsAny(prefX - hw, prefY - hh, prefX + hw, prefY + hh, margin, ignoreOwner)) {
        _addObstacle(prefX - hw, prefY - hh, prefX + hw, prefY + hh, 'label');
        return { x: prefX, y: prefY };
    }

    // Candidate offsets — small increments to stay close to the element
    var sy = hh + 3;   // vertical step
    var sx = hw + 3;   // horizontal step
    var offsets = [
        { dx: 0, dy: -sy },        // above
        { dx: 0, dy: sy },         // below
        { dx: sx, dy: 0 },         // right
        { dx: -sx, dy: 0 },        // left
        { dx: sx, dy: -sy },       // upper-right
        { dx: -sx, dy: -sy },      // upper-left
        { dx: sx, dy: sy },        // lower-right
        { dx: -sx, dy: sy },       // lower-left
        { dx: 0, dy: -sy * 2 },    // further above
        { dx: 0, dy: sy * 2 },     // further below
    ];

    for (var i = 0; i < offsets.length; i++) {
        var tx = prefX + offsets[i].dx;
        var ty = prefY + offsets[i].dy;
        if (!_overlapsAny(tx - hw, ty - hh, tx + hw, ty + hh, margin, ignoreOwner)) {
            _addObstacle(tx - hw, ty - hh, tx + hw, ty + hh, 'label');
            return { x: tx, y: ty };
        }
    }

    // Fallback: use preferred position
    _addObstacle(prefX - hw, prefY - hh, prefX + hw, prefY + hh, 'label');
    return { x: prefX, y: prefY };
}

/**
 * Darken a hex color by the given amount (0–1).  Memoized.
 */
var _darkenCache = {};
function _darken(hex, amount) {
    if (!hex || hex.length < 7) return hex || '#000';
    var key = hex + '|' + amount;
    if (_darkenCache[key]) return _darkenCache[key];
    var r = parseInt(hex.slice(1, 3), 16);
    var g = parseInt(hex.slice(3, 5), 16);
    var b = parseInt(hex.slice(5, 7), 16);
    r = Math.max(0, Math.round(r * (1 - amount)));
    g = Math.max(0, Math.round(g * (1 - amount)));
    b = Math.max(0, Math.round(b * (1 - amount)));
    var result = '#' + ((1 << 24) + (r << 16) + (g << 8) + b).toString(16).slice(1);
    _darkenCache[key] = result;
    return result;
}

function _showEmpty(show) {
    document.getElementById('empty-message').style.display = show ? 'block' : 'none';
    if (show) {
        var loadEl = document.getElementById('sld-loading');
        if (loadEl) loadEl.style.display = 'none';
    }
    if (show && rootGroup) rootGroup.selectAll('*').remove();
}

function _showLoading(show) {
    var el = document.getElementById('sld-loading');
    if (el) el.style.display = show ? 'block' : 'none';
}

function _showTooltip(event, label, sub) {
    var tt = document.getElementById('sld-tooltip');
    tt.querySelector('.tt-label').textContent = label;
    tt.querySelector('.tt-sub').textContent = sub || '';
    tt.style.display = 'block';
    tt.style.left = (event.clientX + 14) + 'px';
    tt.style.top = (event.clientY - 12) + 'px';
}

function _hideTooltip() {
    document.getElementById('sld-tooltip').style.display = 'none';
}

function _trunc(s, n) {
    return (!s) ? '' : (s.length > n ? s.substring(0, n - 1) + '\u2026' : s);
}


// ══════════════════════════════════════════════════════════════════
// Operational overlay — power flow, generation, prices, system info
// ══════════════════════════════════════════════════════════════════

/** Utilization color: green → yellow → red. */
function _utilColor(ratio) {
    if (ratio < 0) ratio = 0;
    if (ratio > 1) ratio = 1;
    if (ratio < 0.7) return '#27AE60';
    if (ratio < 0.9) return '#F39C12';
    return '#E74C3C';
}

/** Nodal price color: blue (low) → white (avg) → red (high). */
function _priceColor(price, minP, maxP) {
    if (maxP <= minP) return '#95A5A6';
    var t = (price - minP) / (maxP - minP);  // 0..1
    // blue → white → red  (t=0 blue, t=0.5 white, t=1 red)
    if (t < 0.5) {
        var s = t / 0.5;  // 0..1
        var r = Math.round(52 + s * (255 - 52));
        var g = Math.round(152 + s * (255 - 152));
        var b = Math.round(219 + s * (255 - 219));
        return 'rgb(' + r + ',' + g + ',' + b + ')';
    } else {
        var s = (t - 0.5) / 0.5;
        var r = Math.round(255);
        var g = Math.round(255 - s * (255 - 74));
        var b = Math.round(255 - s * (255 - 60));
        return 'rgb(' + r + ',' + g + ',' + b + ')';
    }
}

/** Format MW value for display. */
function _fmtMW(v) {
    if (Math.abs(v) >= 1000) return (v / 1000).toFixed(1) + ' GW';
    if (Math.abs(v) >= 1) return v.toFixed(0) + ' MW';
    return v.toFixed(1) + ' MW';
}

/**
 * Draw/update the operational overlay on the SLD.
 * Called from Python via sld_widget.update_operational_data().
 *
 * @param {string} jsonStr - JSON snapshot from SldResultsLoader.get_timestep()
 */
function updateOperationalData(jsonStr) {
    var ops;
    try { ops = JSON.parse(jsonStr); } catch(e) {
        console.error('SLD ops: bad JSON', e); return;
    }
    currentOpsData = ops;
    _drawOperationalData(ops);
}

function _drawOperationalData(ops) {
    // Remove previous overlay
    rootGroup.selectAll('.layer-ops').remove();
    svg.selectAll('.ops-info-bar').remove();

    // Create overlay layer ON TOP of everything
    var gOps = rootGroup.append('g').attr('class', 'layer-ops');

    // ── Equipment overlays (generators, batteries, loads) ──
    _drawEquipmentOverlay(gOps, ops);

    // ── Edge flow overlays ──
    _drawEdgeFlowOverlay(gOps, ops);

    // ── Nodal price badges ──
    _drawPriceBadges(gOps, ops);

    // ── Reserve badges (Level 1) ──
    _drawReserveBadges(gOps, ops);

    // ── Voltage angle labels (Level 1) ──
    _drawVoltageAngles(gOps, ops);

    // ── AC Power Flow overlays (only when power_flow data present) ──
    _drawVoltageBadges(gOps, ops);
    _drawReactivePowerOverlay(gOps, ops);
    _drawLineLossLabels(gOps, ops);
    _drawShortCircuitBadges(gOps, ops);
    _drawPowerFlowStatusBadge(ops);

    // ── Frequency gauge (Level 3) ──
    _drawFrequencyGauge(gOps, ops);

    // ── System info bar (fixed, outside rootGroup) ──
    _drawSystemInfoBar(ops);

    _indexCullLayer('layer-ops');
    _scheduleViewUpdate(true);
}

/** Remove operational overlay. */
function clearOperationalData() {
    currentOpsData = null;
    _ctgJson = null;
    if (rootGroup) {
        rootGroup.selectAll('.layer-ops').remove();
        rootGroup.selectAll('.layer-contingency').remove();
    }
    if (svg) {
        svg.selectAll('.ops-info-bar').remove();
        svg.selectAll('.freq-gauge').remove();
        svg.selectAll('.contingency-badge').remove();
        svg.selectAll('.pf-status-badge').remove();
    }
}

/** Draw utilization bars and value labels on generators, batteries, loads. */
function _drawEquipmentOverlay(gOps, ops) {
    var gens = ops.generators || {};
    var bats = ops.batteries || {};
    var loads = ops.loads || {};

    // Iterate over registered equipment elements
    Object.keys(elementRegistry).forEach(function(key) {
        var entry = elementRegistry[key];
        var parts = key.split(':');
        var eType = parts[0];
        var eId = parts[1];

        // Find the equipment group's transform to get position
        var group = entry.group;
        if (!group || !group.node()) return;
        var transform = group.attr('transform');
        if (!transform) return;
        var match = transform.match(/translate\(\s*([\d.e+-]+)\s*,\s*([\d.e+-]+)\s*\)/);
        if (!match) return;
        var cx = parseFloat(match[1]);
        var cy = parseFloat(match[2]);

        var barData = null;   // { ratio, label, color }
        var barW = 32, barH = 5;

        if (eType === 'generator' && gens[eId]) {
            var g = gens[eId];
            var ratio = g.capacity_mw > 0 ? g.output_mw / g.capacity_mw : 0;
            barData = { ratio: ratio, label: _fmtMW(g.output_mw), color: _utilColor(ratio) };
            // Curtailment indicator
            if (g.curtailment_mw > 0.5) {
                gOps.append('circle')
                    .attr('cx', cx).attr('cy', cy).attr('r', 22)
                    .attr('fill', 'none').attr('stroke', '#E74C3C')
                    .attr('stroke-width', 2).attr('stroke-dasharray', '4,3')
                    .attr('opacity', 0.8);
            }
            // Generator status indicators (Level 1)
            if (g.status === 0) {
                // Offline: gray overlay
                gOps.append('circle')
                    .attr('cx', cx).attr('cy', cy).attr('r', 18)
                    .attr('fill', '#95A5A6').attr('opacity', 0.4);
                gOps.append('text')
                    .attr('x', cx).attr('y', cy + 1)
                    .attr('text-anchor', 'middle').attr('dominant-baseline', 'central')
                    .attr('font-family', 'Segoe UI, Roboto, sans-serif')
                    .attr('font-size', '8px').attr('font-weight', '700')
                    .attr('fill', '#2C3E50').text(_t('web.sld.gen_off'));
                barData = null;  // Don't draw utilization bar for offline generators
            } else if (g.is_startup) {
                // Startup: green upward arrow
                gOps.append('text')
                    .attr('x', cx + 18).attr('y', cy - 12)
                    .attr('text-anchor', 'middle').attr('dominant-baseline', 'central')
                    .attr('font-size', '14px').attr('fill', '#27AE60').text('\u25B2');
            } else if (g.is_shutdown) {
                // Shutdown: red downward arrow
                gOps.append('text')
                    .attr('x', cx + 18).attr('y', cy - 12)
                    .attr('text-anchor', 'middle').attr('dominant-baseline', 'central')
                    .attr('font-size', '14px').attr('fill', '#E74C3C').text('\u25BC');
            }
        } else if (eType === 'battery' && bats[eId]) {
            var b = bats[eId];
            var net = b.discharge_mw - b.charge_mw;
            var socRatio = b.capacity_mwh > 0 ? b.soc_mwh / b.capacity_mwh : 0;
            var lbl = net > 0.1 ? '+' + _fmtMW(net) : net < -0.1 ? _fmtMW(net) : _t('web.sld.battery_idle');
            barData = { ratio: socRatio, label: lbl + ' (' + (socRatio * 100).toFixed(0) + '%)', color: _utilColor(1 - socRatio) };
        } else if (eType === 'load' && loads[eId]) {
            var l = loads[eId];
            barData = { ratio: 1, label: _fmtMW(l.demand_mw), color: '#E67E22' };
            if (l.shed_mw > 0.1) {
                barData.color = '#E74C3C';
                barData.label = _t('web.sld.load_with_shed', {demand: _fmtMW(l.demand_mw), shed: _fmtMW(l.shed_mw)});
            }
        }

        if (!barData) return;

        // Draw small horizontal utilization bar below equipment symbol
        var barY = cy + 22;
        gOps.append('rect')
            .attr('x', cx - barW / 2).attr('y', barY)
            .attr('width', barW).attr('height', barH).attr('rx', 2)
            .attr('fill', '#E0E0E0').attr('opacity', 0.6);
        gOps.append('rect')
            .attr('x', cx - barW / 2).attr('y', barY)
            .attr('width', barW * Math.min(barData.ratio, 1)).attr('height', barH).attr('rx', 2)
            .attr('fill', barData.color).attr('opacity', 0.85);

        // Value label below bar
        gOps.append('text')
            .attr('x', cx).attr('y', barY + barH + 11)
            .attr('text-anchor', 'middle').attr('dominant-baseline', 'auto')
            .attr('font-family', 'Segoe UI, Roboto, sans-serif')
            .attr('font-size', '9px').attr('font-weight', '600')
            .attr('fill', barData.color)
            .text(barData.label);
    });
}

/** Draw flow arrows and utilization coloring on transmission edges. */
function _drawEdgeFlowOverlay(gOps, ops) {
    var lines = ops.lines || {};

    Object.keys(lines).forEach(function(edgeId) {
        var flow = lines[edgeId];
        var entry = elementRegistry['line:' + edgeId.replace('edge_', '')];
        if (!entry) return;

        var group = entry.group;
        if (!group || !group.node()) return;

        // Find the path element inside this edge group
        var pathEl = group.select('path.edge-path');
        if (pathEl.empty()) pathEl = group.select('path');
        if (pathEl.empty()) return;

        var cap = flow.capacity_mw || 1;
        var util = Math.abs(flow.flow_mw) / cap;
        var color = _utilColor(util);

        // Color the edge path by utilization
        pathEl.attr('stroke', color).attr('stroke-width', Math.max(2.5, 1.5 + util * 3));

        // Flow direction arrow marker at midpoint
        var pathNode = pathEl.node();
        if (pathNode && pathNode.getTotalLength) {
            var totalLen = pathNode.getTotalLength();
            var midPt = pathNode.getPointAtLength(totalLen / 2);
            var nearPt = pathNode.getPointAtLength(totalLen / 2 + 2);
            var angle = Math.atan2(nearPt.y - midPt.y, nearPt.x - midPt.x) * 180 / Math.PI;
            if (flow.flow_mw < 0) angle += 180;

            // Arrow head
            var arrSize = 7;
            gOps.append('polygon')
                .attr('points', '0,' + (-arrSize) + ' ' + (arrSize * 1.5) + ',0 0,' + arrSize)
                .attr('transform', 'translate(' + midPt.x + ',' + midPt.y + ') rotate(' + angle + ')')
                .attr('fill', color).attr('opacity', 0.9);
        }

        // Flow label near midpoint
        if (pathNode && pathNode.getTotalLength) {
            var totalLen2 = pathNode.getTotalLength();
            var lblPt = pathNode.getPointAtLength(totalLen2 * 0.4);
            var dir = flow.flow_mw >= 0 ? '\u2192' : '\u2190';
            var util = flow.utilization_pct != null ? flow.utilization_pct : 0;
            var txt = dir + ' ' + _fmtMW(Math.abs(flow.flow_mw)) + ' (' + util.toFixed(0) + '%)';

            var tw = txt.length * 5.5 + 10;
            gOps.append('rect')
                .attr('x', lblPt.x - tw / 2).attr('y', lblPt.y - 18)
                .attr('width', tw).attr('height', 16).attr('rx', 3)
                .attr('fill', 'rgba(255,255,255,0.92)').attr('stroke', color)
                .attr('stroke-width', 0.8);
            gOps.append('text')
                .attr('x', lblPt.x).attr('y', lblPt.y - 10)
                .attr('text-anchor', 'middle').attr('dominant-baseline', 'central')
                .attr('font-family', 'Segoe UI, Roboto, sans-serif')
                .attr('font-size', '9px').attr('font-weight', '600')
                .attr('fill', color).text(txt);
        }
    });
}

/** Draw nodal price badges near buses. */
function _drawPriceBadges(gOps, ops) {
    var nodes = ops.nodes || {};
    var prices = [];
    Object.keys(nodes).forEach(function(k) {
        var p = nodes[k].price;
        if (p !== undefined && p !== null) prices.push(p);
    });
    if (prices.length === 0) return;
    var minP = Math.min.apply(null, prices);
    var maxP = Math.max.apply(null, prices);
    if (minP === maxP && minP === 0) return;  // Skip when all prices are zero

    // Map node_index → first bus_id for that node
    var nodeToBus = {};
    Object.keys(busLayout).forEach(function(bid) {
        var bl = busLayout[bid];
        var ni = bl.parentNode;
        if (ni !== undefined && !nodeToBus[ni]) {
            nodeToBus[ni] = bid;
        }
    });

    Object.keys(nodes).forEach(function(nodeIdx) {
        var price = nodes[nodeIdx].price;
        if (price === undefined || price === null) return;
        var bid = nodeToBus[nodeIdx];
        if (!bid || !busLayout[bid]) return;
        var bl = busLayout[bid];

        var px, py;
        if (bl.orientation === 90) {
            px = bl.x - 12;
            py = bl.y - 14;
        } else {
            px = bl.x + bl.barLen + 10;
            py = bl.y - 2;
        }

        var bgColor = _priceColor(price, minP, maxP);
        var txtColor = (price > (minP + maxP) * 0.6) ? '#FFF' : '#2C3E50';
        var label = '$' + price.toFixed(1);
        var tw = label.length * 6 + 8;

        gOps.append('rect')
            .attr('x', px - tw / 2).attr('y', py - 8)
            .attr('width', tw).attr('height', 16).attr('rx', 3)
            .attr('fill', bgColor).attr('stroke', _darken(bgColor, 0.2))
            .attr('stroke-width', 0.6).attr('opacity', 0.9);
        gOps.append('text')
            .attr('x', px).attr('y', py)
            .attr('text-anchor', 'middle').attr('dominant-baseline', 'central')
            .attr('font-family', 'Segoe UI, Roboto, sans-serif')
            .attr('font-size', '9px').attr('font-weight', '700')
            .attr('fill', txtColor).text(label);
    });
}

/** Draw reserve badges near each node's bus (Level 1). */
function _drawReserveBadges(gOps, ops) {
    var nodes = ops.nodes || {};

    // Map node_index → first bus_id
    var nodeToBus = {};
    Object.keys(busLayout).forEach(function(bid) {
        var bl = busLayout[bid];
        var ni = bl.parentNode;
        if (ni !== undefined && !nodeToBus[ni]) {
            nodeToBus[ni] = bid;
        }
    });

    Object.keys(nodes).forEach(function(nodeIdx) {
        var nd = nodes[nodeIdx];
        var resStatic = nd.reserve_static_mw || 0;
        var resDynamic = nd.reserve_dynamic_mw || 0;
        if (resStatic === 0 && resDynamic === 0) return;

        var bid = nodeToBus[nodeIdx];
        if (!bid || !busLayout[bid]) return;
        var bl = busLayout[bid];

        var px, py;
        if (bl.orientation === 90) {
            px = bl.x + 14;
            py = bl.y + bl.barLen + 8;
        } else {
            px = bl.x - 14;
            py = bl.y + 14;
        }

        var hasLoss = (nd.reserve_static_loss_mw || 0) > 0.1 || (nd.reserve_dynamic_loss_mw || 0) > 0.1;
        var bgColor = hasLoss ? '#E74C3C' : '#27AE60';
        var label = _t('web.sld.reserve_badge', {static: resStatic.toFixed(0), dynamic: resDynamic.toFixed(0)});
        var tw = label.length * 5 + 10;

        gOps.append('rect')
            .attr('x', px - tw / 2).attr('y', py - 7)
            .attr('width', tw).attr('height', 14).attr('rx', 3)
            .attr('fill', bgColor).attr('opacity', 0.85);
        gOps.append('text')
            .attr('x', px).attr('y', py)
            .attr('text-anchor', 'middle').attr('dominant-baseline', 'central')
            .attr('font-family', 'Segoe UI, Roboto, sans-serif')
            .attr('font-size', '8px').attr('font-weight', '600')
            .attr('fill', '#FFF').text(label);
    });
}

/** Draw voltage angle labels near each bus (Level 1). */
function _drawVoltageAngles(gOps, ops) {
    var nodes = ops.nodes || {};

    var nodeToBus = {};
    Object.keys(busLayout).forEach(function(bid) {
        var bl = busLayout[bid];
        var ni = bl.parentNode;
        if (ni !== undefined && !nodeToBus[ni]) {
            nodeToBus[ni] = bid;
        }
    });

    Object.keys(nodes).forEach(function(nodeIdx) {
        var nd = nodes[nodeIdx];
        var angle = nd.voltage_angle_deg;
        if (angle === undefined || angle === 0) return;

        var bid = nodeToBus[nodeIdx];
        if (!bid || !busLayout[bid]) return;
        var bl = busLayout[bid];

        var px, py;
        if (bl.orientation === 90) {
            px = bl.x + bl.barLen + 8;
            py = bl.y + 10;
        } else {
            px = bl.x + bl.barLen / 2;
            py = bl.y - 12;
        }

        var absAngle = Math.abs(angle);
        var color = absAngle < 10 ? '#27AE60' : absAngle < 20 ? '#F39C12' : '#E74C3C';
        var label = '\u03B8=' + angle.toFixed(1) + '\u00B0';

        gOps.append('text')
            .attr('x', px).attr('y', py)
            .attr('text-anchor', 'middle').attr('dominant-baseline', 'central')
            .attr('font-family', 'Segoe UI, Roboto, sans-serif')
            .attr('font-size', '8px').attr('font-weight', '500')
            .attr('fill', color).text(label);
    });
}

/** Draw compact frequency gauge in upper-right corner (Level 3). */
function _drawFrequencyGauge(gOps, ops) {
    var freq = (ops.system || {}).frequency;
    svg.selectAll('.freq-gauge').remove();
    if (!freq) return;

    // ── Position below the legend, same x and width ──
    var cw = svg.node().clientWidth || 800;
    var padX = 10, padY = 8;
    var gw, gx, gy;
    if (_legendBounds) {
        gw = _legendBounds.w;
        gx = _legendBounds.x;
        gy = _legendBounds.y + _legendBounds.h + 8;  // 8px gap below legend
    } else {
        gw = 156;
        gx = cw - gw - 12;
        gy = 12;
    }

    // Adapt ranges to system nominal frequency
    var fNom = freq.f_nom_hz || 50.0;
    var fMin = fNom - 2.0;
    var fMax = fNom + 2.0;
    var nadirColor = freq.is_stable ? '#27AE60' : '#E74C3C';
    var rocofColor = freq.rocof_ok ? '#27AE60' : '#E74C3C';

    // ── Layout ──
    var rowH = 18;
    var titleH = 20;
    var barSectionH = 32;  // bar + nadir label + scale labels
    var nMetricRows = 3;   // ROCOF, H/ΔP, Nadir/Status
    var gh = titleH + barSectionH + nMetricRows * rowH + padY * 2;

    var fg = svg.append('g').attr('class', 'freq-gauge')
        .attr('transform', 'translate(' + gx + ',' + gy + ')');

    // ── Background (matches legend style) ──
    fg.append('rect')
        .attr('x', -1).attr('y', -1)
        .attr('width', gw + 2).attr('height', gh + 2)
        .attr('rx', 6).attr('fill', 'rgba(0,0,0,0.03)').attr('stroke', 'none');
    fg.append('rect')
        .attr('width', gw).attr('height', gh)
        .attr('rx', 6)
        .attr('fill', 'rgba(255,255,255,0.92)')
        .attr('stroke', freq.is_stable ? T.groupBorder : '#E74C3C')
        .attr('stroke-width', 1);

    // ── Title ──
    fg.append('text')
        .attr('x', padX).attr('y', titleH - 4)
        .attr('font-family', 'Segoe UI, Roboto, sans-serif')
        .attr('font-size', '10px').attr('font-weight', '700')
        .attr('fill', T.groupTitle)
        .text(_t('web.sld.freq_title', {f: fNom.toFixed(0)}));

    // ── Status indicator on title row ──
    var statusLabel = freq.is_stable ? _t('web.sld.freq_stable') : _t('web.sld.freq_unstable');
    fg.append('text')
        .attr('x', gw - padX).attr('y', titleH - 4)
        .attr('text-anchor', 'end')
        .attr('font-family', 'Segoe UI, Roboto, sans-serif')
        .attr('font-size', '8px').attr('font-weight', '700')
        .attr('fill', nadirColor)
        .text(statusLabel);

    // ── Horizontal bar gauge ──
    var barX = padX;
    var barY = titleH + padY;
    var barW = gw - padX * 2;
    var barH = 8;

    fg.append('rect')
        .attr('x', barX).attr('y', barY)
        .attr('width', barW).attr('height', barH).attr('rx', 2)
        .attr('fill', '#E2E6EA');

    // Color zones adapted to fNom
    var zones = [
        { from: fMin, to: fNom - 1, color: '#E74C3C' },
        { from: fNom - 1, to: fNom - 0.5, color: '#F39C12' },
        { from: fNom - 0.5, to: fNom + 0.5, color: '#27AE60' },
        { from: fNom + 0.5, to: fNom + 1, color: '#F39C12' },
        { from: fNom + 1, to: fMax, color: '#E74C3C' }
    ];
    zones.forEach(function(z) {
        var x1 = barX + (z.from - fMin) / (fMax - fMin) * barW;
        var x2 = barX + (z.to - fMin) / (fMax - fMin) * barW;
        fg.append('rect')
            .attr('x', x1).attr('y', barY)
            .attr('width', x2 - x1).attr('height', barH)
            .attr('fill', z.color).attr('opacity', 0.5);
    });

    // Nadir needle
    var nadirPos = (freq.nadir_hz - fMin) / (fMax - fMin);
    nadirPos = Math.max(0, Math.min(1, nadirPos));
    var needleX = barX + nadirPos * barW;
    fg.append('line')
        .attr('x1', needleX).attr('y1', barY - 2)
        .attr('x2', needleX).attr('y2', barY + barH + 2)
        .attr('stroke', T.groupTitle).attr('stroke-width', 2);

    // Scale labels
    fg.append('text')
        .attr('x', barX).attr('y', barY - 3)
        .attr('text-anchor', 'start')
        .attr('font-family', 'Segoe UI, Roboto, sans-serif')
        .attr('font-size', '7px').attr('fill', T.labelText).text(fMin.toFixed(0));
    fg.append('text')
        .attr('x', barX + barW).attr('y', barY - 3)
        .attr('text-anchor', 'end')
        .attr('font-family', 'Segoe UI, Roboto, sans-serif')
        .attr('font-size', '7px').attr('fill', T.labelText).text(fMax.toFixed(0));

    // Nadir value below bar
    fg.append('text')
        .attr('x', needleX).attr('y', barY + barH + 10)
        .attr('text-anchor', 'middle')
        .attr('font-family', 'Segoe UI, Roboto, sans-serif')
        .attr('font-size', '8px').attr('font-weight', '600')
        .attr('fill', nadirColor)
        .text(_t('web.sld.nadir', {hz: freq.nadir_hz.toFixed(2)}));

    // ── Metric rows (below bar section) ──
    var curY = titleH + barSectionH + padY;

    // Row 1: ROCOF
    fg.append('text')
        .attr('x', padX).attr('y', curY + rowH / 2 + 1)
        .attr('dominant-baseline', 'central')
        .attr('font-family', 'Segoe UI, Roboto, sans-serif')
        .attr('font-size', '9px').attr('fill', T.labelText)
        .text('ROCOF');
    fg.append('text')
        .attr('x', gw - padX).attr('y', curY + rowH / 2 + 1)
        .attr('text-anchor', 'end').attr('dominant-baseline', 'central')
        .attr('font-family', 'Segoe UI, Roboto, sans-serif')
        .attr('font-size', '9px').attr('font-weight', '600')
        .attr('fill', rocofColor)
        .text(freq.rocof_hz_s.toFixed(2) + ' Hz/s');
    curY += rowH;

    // Row 2: System inertia
    fg.append('text')
        .attr('x', padX).attr('y', curY + rowH / 2 + 1)
        .attr('dominant-baseline', 'central')
        .attr('font-family', 'Segoe UI, Roboto, sans-serif')
        .attr('font-size', '9px').attr('fill', T.labelText)
        .text(_t('web.sld.inertia_h'));
    fg.append('text')
        .attr('x', gw - padX).attr('y', curY + rowH / 2 + 1)
        .attr('text-anchor', 'end').attr('dominant-baseline', 'central')
        .attr('font-family', 'Segoe UI, Roboto, sans-serif')
        .attr('font-size', '9px').attr('font-weight', '600')
        .attr('fill', T.labelText)
        .text(freq.h_total_mws.toFixed(0) + ' MW\u00B7s');
    curY += rowH;

    // Row 3: Power imbalance
    fg.append('text')
        .attr('x', padX).attr('y', curY + rowH / 2 + 1)
        .attr('dominant-baseline', 'central')
        .attr('font-family', 'Segoe UI, Roboto, sans-serif')
        .attr('font-size', '9px').attr('fill', T.labelText)
        .text(_t('web.sld.delta_p_loss'));
    fg.append('text')
        .attr('x', gw - padX).attr('y', curY + rowH / 2 + 1)
        .attr('text-anchor', 'end').attr('dominant-baseline', 'central')
        .attr('font-family', 'Segoe UI, Roboto, sans-serif')
        .attr('font-size', '9px').attr('font-weight', '600')
        .attr('fill', T.labelText)
        .text(freq.delta_p_mw.toFixed(0) + ' MW');
}

/** Update SLD with contingency analysis results (Level 2).
 *  Called from Python via sld_widget.update_contingency_data().
 *  @param {string} jsonStr - JSON from ContingencyResult
 */
function updateContingencyData(jsonStr) {
    var ctg;
    try { ctg = JSON.parse(jsonStr); } catch(e) {
        console.error('SLD contingency: bad JSON', e); return;
    }
    _ctgJson = jsonStr;

    // Remove previous contingency overlay
    rootGroup.selectAll('.layer-contingency').remove();
    svg.selectAll('.contingency-badge').remove();

    var gCtg = rootGroup.append('g').attr('class', 'layer-contingency');
    setTimeout(function() { _indexCullLayer('layer-contingency'); _scheduleViewUpdate(true); }, 0);

    // ── Mark the tripped element ──
    var tripKey = null;
    if (ctg.contingency_type === 'generator') {
        tripKey = 'generator:' + ctg.element_id;
    } else if (ctg.contingency_type === 'line') {
        tripKey = 'line:edge_' + ctg.element_id;
    }

    if (tripKey && elementRegistry[tripKey]) {
        var tripEntry = elementRegistry[tripKey];
        var tripGroup = tripEntry.group;
        if (tripGroup && tripGroup.node()) {
            var transform = tripGroup.attr('transform');
            var match = transform ? transform.match(/translate\(\s*([\d.e+-]+)\s*,\s*([\d.e+-]+)\s*\)/) : null;
            if (match) {
                var tx = parseFloat(match[1]);
                var ty = parseFloat(match[2]);
                // Red X cross over tripped element
                gCtg.append('line')
                    .attr('x1', tx - 14).attr('y1', ty - 14)
                    .attr('x2', tx + 14).attr('y2', ty + 14)
                    .attr('stroke', '#E74C3C').attr('stroke-width', 3).attr('opacity', 0.9);
                gCtg.append('line')
                    .attr('x1', tx + 14).attr('y1', ty - 14)
                    .attr('x2', tx - 14).attr('y2', ty + 14)
                    .attr('stroke', '#E74C3C').attr('stroke-width', 3).attr('opacity', 0.9);
            }
        }
    }

    // ── Highlight overloaded lines ──
    var overloaded = ctg.overloaded_lines || [];
    overloaded.forEach(function(ol) {
        var lineKey = 'line:' + ol.edge_id.replace('edge_', '');
        var entry = elementRegistry[lineKey];
        if (!entry) return;
        var group = entry.group;
        if (!group || !group.node()) return;

        var pathEl = group.select('path.edge-path');
        if (pathEl.empty()) pathEl = group.select('path');
        if (pathEl.empty()) return;

        // Thick red stroke for overloaded lines
        pathEl.attr('stroke', '#E74C3C').attr('stroke-width', 5)
            .attr('stroke-dasharray', '8,4');

        // Overload label
        var pathNode = pathEl.node();
        if (pathNode && pathNode.getTotalLength) {
            var totalLen = pathNode.getTotalLength();
            var lblPt = pathNode.getPointAtLength(totalLen * 0.6);
            var olLabel = _t('web.sld.overload_badge', {pct: ol.overload_pct.toFixed(0)});
            var tw = olLabel.length * 5.5 + 10;

            gCtg.append('rect')
                .attr('x', lblPt.x - tw / 2).attr('y', lblPt.y - 20)
                .attr('width', tw).attr('height', 16).attr('rx', 3)
                .attr('fill', '#E74C3C').attr('opacity', 0.9);
            gCtg.append('text')
                .attr('x', lblPt.x).attr('y', lblPt.y - 12)
                .attr('text-anchor', 'middle').attr('dominant-baseline', 'central')
                .attr('font-family', 'Segoe UI, Roboto, sans-serif')
                .attr('font-size', '8px').attr('font-weight', '700')
                .attr('fill', '#FFF').text(olLabel);
        }
    });

    // ── Load shedding badges ──
    var loadShed = ctg.load_shed_mw || {};
    var nodeToBus = {};
    Object.keys(busLayout).forEach(function(bid) {
        var bl = busLayout[bid];
        if (bl.parentNode !== undefined && !nodeToBus[bl.parentNode]) {
            nodeToBus[bl.parentNode] = bid;
        }
    });

    Object.keys(loadShed).forEach(function(nodeIdx) {
        var shedMW = loadShed[nodeIdx];
        if (shedMW < 0.1) return;
        var bid = nodeToBus[nodeIdx];
        if (!bid || !busLayout[bid]) return;
        var bl = busLayout[bid];

        var px = bl.x + bl.barLen / 2;
        var py = bl.y + 24;
        var label = _t('web.sld.shed_badge', {power: _fmtMW(shedMW)});
        var tw = label.length * 5.5 + 10;

        gCtg.append('rect')
            .attr('x', px - tw / 2).attr('y', py - 7)
            .attr('width', tw).attr('height', 14).attr('rx', 3)
            .attr('fill', '#E74C3C').attr('opacity', 0.9);
        gCtg.append('text')
            .attr('x', px).attr('y', py)
            .attr('text-anchor', 'middle').attr('dominant-baseline', 'central')
            .attr('font-family', 'Segoe UI, Roboto, sans-serif')
            .attr('font-size', '8px').attr('font-weight', '700')
            .attr('fill', '#FFF').text(label);
    });

    // ── Voltage violations from AC contingency ──
    var voltViol = ctg.voltage_violations || [];
    voltViol.forEach(function(vv) {
        var bid = vv.bus_id;
        var bl = busLayout[bid];
        if (!bl) return;

        var px, py;
        if (bl.orientation === 90) {
            px = bl.x - 14;
            py = bl.y - 22;
        } else {
            px = bl.x + bl.barLen / 2;
            py = bl.y - 20;
        }

        var label = 'V=' + vv.vm_pu.toFixed(3) + ' pu';
        var tw = label.length * 5.5 + 8;
        var color = '#E74C3C';

        gCtg.append('rect')
            .attr('x', px - tw / 2).attr('y', py - 7)
            .attr('width', tw).attr('height', 14).attr('rx', 3)
            .attr('fill', color).attr('opacity', 0.9);
        gCtg.append('text')
            .attr('x', px).attr('y', py)
            .attr('text-anchor', 'middle').attr('dominant-baseline', 'central')
            .attr('font-family', 'Segoe UI, Roboto, sans-serif')
            .attr('font-size', '8px').attr('font-weight', '700')
            .attr('fill', '#FFF').text(label);
    });

    // ── Security status badge (center-top) ──
    var badgeG = svg.append('g').attr('class', 'contingency-badge');
    var cw = svg.node().clientWidth || 800;

    // Build detail lines
    var descText = ctg.element_description || '';
    var detailLines = [];
    var overloaded = ctg.overloaded_lines || [];
    var totalShed = ctg.total_load_shed_mw || 0;
    var voltViol = ctg.voltage_violations || [];

    if (overloaded.length > 0) {
        var worstOL = overloaded.reduce(function(a, b) {
            return (a.overload_pct || 0) > (b.overload_pct || 0) ? a : b;
        });
        var olArgs = {n: overloaded.length, pct: (worstOL.overload_pct || 0).toFixed(0),
                      line: worstOL.line_id};
        detailLines.push(worstOL.line_id ? _t('web.sld.ctg_overloads_line', olArgs)
                                         : _t('web.sld.ctg_overloads', olArgs));
    }
    if (totalShed > 0.1) {
        detailLines.push(_t('web.sld.ctg_load_shedding', {mw: totalShed.toFixed(1)}));
    }
    if (voltViol.length > 0) {
        var worstV = voltViol.reduce(function(a, b) {
            return Math.abs(a.vm_pu - 1.0) > Math.abs(b.vm_pu - 1.0) ? a : b;
        });
        detailLines.push(_t('web.sld.ctg_voltage_violations',
            {n: voltViol.length, pu: worstV.vm_pu.toFixed(3), bus: worstV.bus_id}));
    }
    // Integrated N-1 assessment fields (frequency, severity)
    if (ctg.has_frequency_violation) {
        detailLines.push(_t('web.sld.ctg_frequency', {rocof: (ctg.rocof_hz_per_s || 0).toFixed(2),
                                                      nadir: (ctg.nadir_hz || 0).toFixed(2)}));
    }
    if (ctg.severity_score !== undefined && ctg.severity_score > 0) {
        var score = ctg.severity_score.toFixed(1);
        detailLines.push(ctg.binding_constraint
            ? _t('web.sld.ctg_severity_binding',
                 {score: score, constraint: _bindingLabel(ctg.binding_constraint)})
            : _t('web.sld.ctg_severity', {score: score}));
    }
    // Use integrated is_n1_secure if present, otherwise fall back to is_secure
    var isSecure = (ctg.is_n1_secure !== undefined) ? ctg.is_n1_secure : ctg.is_secure;
    if (isSecure) {
        detailLines.push(_t('web.sld.ctg_secure_detail'));
    }

    var statusColor = isSecure ? '#27AE60' : '#E74C3C';
    var statusText = isSecure ? _t('web.sld.n1_secure') : _t('web.sld.n1_insecure');
    var bw = 340;            // wider when a translation needs it
    detailLines.forEach(function(s) { bw = Math.max(bw, _textWidth(s, 9) + 24); });
    var lineH = 13;
    var bh = 32 + detailLines.length * lineH;
    var bx = (cw - bw) / 2;  // centered horizontally
    var by = 8;               // near top

    badgeG.append('rect')
        .attr('x', bx).attr('y', by)
        .attr('width', bw).attr('height', bh).attr('rx', 6)
        .attr('fill', 'rgba(44,62,80,0.94)')
        .attr('stroke', statusColor).attr('stroke-width', 2);

    // Status title
    badgeG.append('text')
        .attr('x', bx + bw / 2).attr('y', by + 13)
        .attr('text-anchor', 'middle').attr('dominant-baseline', 'central')
        .attr('font-family', 'Segoe UI, Roboto, sans-serif')
        .attr('font-size', '11px').attr('font-weight', '700')
        .attr('fill', statusColor).text(statusText + '  \u2014  ' + descText);

    // Detail lines
    for (var di = 0; di < detailLines.length; di++) {
        var dColor = isSecure ? '#95A5A6' : '#F5B7B1';
        badgeG.append('text')
            .attr('x', bx + 12).attr('y', by + 27 + di * lineH)
            .attr('text-anchor', 'start').attr('dominant-baseline', 'central')
            .attr('font-family', 'Segoe UI, Roboto, sans-serif')
            .attr('font-size', '9px').attr('fill', dColor)
            .text(detailLines[di]);
    }
}

/** Readable name of an N-1 binding constraint id (n1_assessment.py). */
function _bindingLabel(id) {
    switch (id) {
        case 'thermal':   return _t('web.sld.binding_thermal');
        case 'frequency': return _t('web.sld.binding_frequency');
        case 'voltage':   return _t('web.sld.binding_voltage');
        case 'none':      return _t('web.sld.binding_none');
        default:          return id;
    }
}

/** Remove contingency overlay. */
function clearContingencyData() {
    _ctgJson = null;
    if (rootGroup) rootGroup.selectAll('.layer-contingency').remove();
    if (svg) {
        svg.selectAll('.contingency-badge').remove();
    }
}

/** Draw voltage magnitude badges at each bus (AC PF). */
function _drawVoltageBadges(gOps, ops) {
    var nodes = ops.nodes || {};
    var pf = (ops.system || {}).power_flow;
    if (!pf) return;  // Only draw when AC PF data present

    var nodeToBus = {};
    Object.keys(busLayout).forEach(function(bid) {
        var bl = busLayout[bid];
        if (bl.parentNode !== undefined && !nodeToBus[bl.parentNode]) {
            nodeToBus[bl.parentNode] = bid;
        }
    });

    Object.keys(nodes).forEach(function(nodeIdx) {
        var nd = nodes[nodeIdx];
        var vm = nd.vm_pu;
        if (vm === undefined || vm === 1.0) return;  // Skip default/unset

        var bid = nodeToBus[nodeIdx];
        if (!bid || !busLayout[bid]) return;
        var bl = busLayout[bid];

        var px, py;
        if (bl.orientation === 90) {
            px = bl.x - 12;
            py = bl.y + bl.barLen + 22;
        } else {
            px = bl.x + bl.barLen + 10;
            py = bl.y + 14;
        }

        // Color by voltage range
        var color;
        if (vm >= 0.95 && vm <= 1.05) color = '#27AE60';       // green: normal
        else if (vm >= 0.90 && vm <= 1.10) color = '#F39C12';   // yellow: warning
        else color = '#E74C3C';                                   // red: violation

        var label = 'V=' + vm.toFixed(3) + ' pu';
        var tw = label.length * 5.5 + 8;

        gOps.append('rect')
            .attr('x', px - tw / 2).attr('y', py - 7)
            .attr('width', tw).attr('height', 14).attr('rx', 3)
            .attr('fill', color).attr('opacity', 0.85);
        gOps.append('text')
            .attr('x', px).attr('y', py)
            .attr('text-anchor', 'middle').attr('dominant-baseline', 'central')
            .attr('font-family', 'Segoe UI, Roboto, sans-serif')
            .attr('font-size', '8px').attr('font-weight', '600')
            .attr('fill', '#FFF').text(label);
    });
}

/** Draw reactive power labels on transmission lines (AC PF). */
function _drawReactivePowerOverlay(gOps, ops) {
    var lines = ops.lines || {};
    var pf = (ops.system || {}).power_flow;
    if (!pf) return;

    Object.keys(lines).forEach(function(edgeId) {
        var flow = lines[edgeId];
        var qMvar = flow.q_from_mvar;
        if (qMvar === undefined || qMvar === 0) return;

        var entry = elementRegistry['line:' + edgeId.replace('edge_', '')];
        if (!entry) return;
        var group = entry.group;
        if (!group || !group.node()) return;

        var pathEl = group.select('path.edge-path');
        if (pathEl.empty()) pathEl = group.select('path');
        if (pathEl.empty()) return;

        var pathNode = pathEl.node();
        if (!pathNode || !pathNode.getTotalLength) return;

        var totalLen = pathNode.getTotalLength();
        var lblPt = pathNode.getPointAtLength(totalLen * 0.7);
        var label = 'Q: ' + qMvar.toFixed(1) + ' Mvar';
        var tw = label.length * 5.5 + 8;
        var color = '#9B59B6';  // purple

        gOps.append('rect')
            .attr('x', lblPt.x - tw / 2).attr('y', lblPt.y + 4)
            .attr('width', tw).attr('height', 14).attr('rx', 3)
            .attr('fill', 'rgba(255,255,255,0.92)').attr('stroke', color)
            .attr('stroke-width', 0.8);
        gOps.append('text')
            .attr('x', lblPt.x).attr('y', lblPt.y + 11)
            .attr('text-anchor', 'middle').attr('dominant-baseline', 'central')
            .attr('font-family', 'Segoe UI, Roboto, sans-serif')
            .attr('font-size', '8px').attr('font-weight', '600')
            .attr('fill', color).text(label);
    });
}

/** Draw line loss labels on transmission lines (AC PF). */
function _drawLineLossLabels(gOps, ops) {
    var lines = ops.lines || {};
    var pf = (ops.system || {}).power_flow;
    if (!pf) return;

    Object.keys(lines).forEach(function(edgeId) {
        var flow = lines[edgeId];
        var pLoss = flow.p_loss_mw;
        if (pLoss === undefined || pLoss < 0.01) return;

        var entry = elementRegistry['line:' + edgeId.replace('edge_', '')];
        if (!entry) return;
        var group = entry.group;
        if (!group || !group.node()) return;

        var pathEl = group.select('path.edge-path');
        if (pathEl.empty()) pathEl = group.select('path');
        if (pathEl.empty()) return;

        var pathNode = pathEl.node();
        if (!pathNode || !pathNode.getTotalLength) return;

        var totalLen = pathNode.getTotalLength();
        var lblPt = pathNode.getPointAtLength(totalLen * 0.55);
        var label = _t('web.sld.line_loss', {mw: pLoss.toFixed(2)});
        var tw = label.length * 5.5 + 8;
        var color = '#E67E22';  // orange

        gOps.append('rect')
            .attr('x', lblPt.x - tw / 2).attr('y', lblPt.y - 30)
            .attr('width', tw).attr('height', 14).attr('rx', 3)
            .attr('fill', 'rgba(255,255,255,0.92)').attr('stroke', color)
            .attr('stroke-width', 0.8);
        gOps.append('text')
            .attr('x', lblPt.x).attr('y', lblPt.y - 23)
            .attr('text-anchor', 'middle').attr('dominant-baseline', 'central')
            .attr('font-family', 'Segoe UI, Roboto, sans-serif')
            .attr('font-size', '8px').attr('font-weight', '600')
            .attr('fill', color).text(label);
    });
}

/** Draw short-circuit power badges at each bus. */
function _drawShortCircuitBadges(gOps, ops) {
    var sc = (ops.system || {}).short_circuit;
    if (!sc || !sc.sk_mva) return;

    var nodeToBus = {};
    Object.keys(busLayout).forEach(function(bid) {
        var bl = busLayout[bid];
        if (bl.parentNode !== undefined && !nodeToBus[bl.parentNode]) {
            nodeToBus[bl.parentNode] = bid;
        }
    });

    // Map bus_id to node index for SC data
    Object.keys(sc.sk_mva).forEach(function(busId) {
        var skMva = sc.sk_mva[busId];
        // Find which node this bus belongs to
        var bl = busLayout[busId];
        if (!bl) return;

        var px, py;
        if (bl.orientation === 90) {
            px = bl.x + bl.barLen + 10;
            py = bl.y + bl.barLen / 2;
        } else {
            px = bl.x + bl.barLen / 2;
            py = bl.y + 28;
        }

        // Color by SC power level
        var color;
        if (skMva > 500) color = '#27AE60';       // strong grid
        else if (skMva > 100) color = '#F39C12';   // medium
        else color = '#E74C3C';                     // weak grid

        var label = 'Sk: ' + skMva.toFixed(0) + ' MVA';
        var tw = label.length * 5.5 + 8;

        gOps.append('rect')
            .attr('x', px - tw / 2).attr('y', py - 7)
            .attr('width', tw).attr('height', 14).attr('rx', 3)
            .attr('fill', color).attr('opacity', 0.85);
        gOps.append('text')
            .attr('x', px).attr('y', py)
            .attr('text-anchor', 'middle').attr('dominant-baseline', 'central')
            .attr('font-family', 'Segoe UI, Roboto, sans-serif')
            .attr('font-size', '8px').attr('font-weight', '700')
            .attr('fill', '#FFF').text(label);
    });
}

/** Draw AC power flow status badge in upper-left corner. */
function _drawPowerFlowStatusBadge(ops) {
    var pf = (ops.system || {}).power_flow;
    if (!pf) return;

    svg.selectAll('.pf-status-badge').remove();
    var gBadge = svg.append('g').attr('class', 'pf-status-badge');

    var bx = 10;
    var by = _site ? 48 : 12;    // below the breadcrumb of an open substation
    var bw = 200;
    var bh = 36;

    var statusColor = pf.converged ? '#27AE60' : '#E74C3C';
    var statusText = pf.converged
        ? _t('web.sld.pf_converged', {n: pf.iterations || 0})
        : _t('web.sld.pf_diverged');
    var detailItems = [];
    if (pf.total_losses_mw > 0) detailItems.push(_t('web.sld.losses', {mw: pf.total_losses_mw.toFixed(2)}));
    var nViol = (pf.voltage_violations || []).length;
    if (nViol > 0) detailItems.push(_t('web.sld.v_violations', {n: nViol}));
    var detailText = detailItems.join(' | ');
    bw = Math.max(bw, _textWidth(statusText, 10, true) + 20, _textWidth(detailText, 8) + 20);

    gBadge.append('rect')
        .attr('x', bx).attr('y', by)
        .attr('width', bw).attr('height', bh).attr('rx', 6)
        .attr('fill', 'rgba(44,62,80,0.92)')
        .attr('stroke', statusColor).attr('stroke-width', 1.5);
    gBadge.append('text')
        .attr('x', bx + bw / 2).attr('y', by + 13)
        .attr('text-anchor', 'middle').attr('dominant-baseline', 'central')
        .attr('font-family', 'Segoe UI, Roboto, sans-serif')
        .attr('font-size', '10px').attr('font-weight', '700')
        .attr('fill', statusColor).text(statusText);
    if (detailText) {
        gBadge.append('text')
            .attr('x', bx + bw / 2).attr('y', by + 26)
            .attr('text-anchor', 'middle').attr('dominant-baseline', 'central')
            .attr('font-family', 'Segoe UI, Roboto, sans-serif')
            .attr('font-size', '8px').attr('fill', '#BDC3C7')
            .text(detailText);
    }
}

/** Draw fixed system info bar at bottom of SVG. */
function _drawSystemInfoBar(ops) {
    svg.selectAll('.ops-info-bar').remove();
    var sys = ops.system || {};
    if (!sys.year && !sys.hour) return;

    var cw = svg.node().clientWidth || 800;
    var ch = svg.node().clientHeight || 600;

    var items = [];
    if (sys.year) items.push(_t('web.sld.info_year', {year: sys.year}));
    if (sys.hour !== undefined) items.push(_t('web.sld.info_hour', {hour: sys.hour}));
    if (sys.re_penetration) items.push(_t('web.sld.info_re', {pct: (sys.re_penetration * 100).toFixed(1)}));
    if (sys.total_demand_mw) items.push(_t('web.sld.info_demand', {power: _fmtMW(sys.total_demand_mw)}));
    if (sys.total_gen_mw) items.push(_t('web.sld.info_gen', {power: _fmtMW(sys.total_gen_mw)}));
    if (sys.co2_tons) items.push('CO\u2082: ' + sys.co2_tons.toFixed(1) + ' t');

    // AC Power flow metrics
    var pf = sys.power_flow;
    if (pf && pf.converged) {
        if (pf.total_losses_mw > 0) items.push(_t('web.sld.losses', {mw: pf.total_losses_mw.toFixed(2)}));
        var nViol = (pf.voltage_violations || []).length;
        if (nViol > 0) items.push(_t('web.sld.info_v_viol', {n: nViol}));
    }

    // Frequency metrics (Level 3)
    var freq = sys.frequency;
    if (freq) {
        if (freq.rocof_hz_s !== undefined) items.push('ROCOF: ' + freq.rocof_hz_s.toFixed(2) + ' Hz/s');
        if (freq.nadir_hz !== undefined) items.push(_t('web.sld.nadir', {hz: freq.nadir_hz.toFixed(2)}));
        if (freq.h_total_mws !== undefined) items.push('H: ' + freq.h_total_mws.toFixed(0) + ' MW\u00B7s');
    }

    var text = items.join('  |  ');
    var barW = Math.max(text.length * 7, _textWidth(text, 11) * 1.15) + 40;
    var barH = 26;
    var bx = (cw - barW) / 2;
    var by = ch - barH - 8;

    var barG = svg.append('g').attr('class', 'ops-info-bar');
    barG.append('rect')
        .attr('x', bx).attr('y', by)
        .attr('width', barW).attr('height', barH).attr('rx', 6)
        .attr('fill', 'rgba(44, 62, 80, 0.88)')
        .attr('stroke', 'rgba(255,255,255,0.3)').attr('stroke-width', 0.5);
    barG.append('text')
        .attr('x', bx + barW / 2).attr('y', by + barH / 2)
        .attr('text-anchor', 'middle').attr('dominant-baseline', 'central')
        .attr('font-family', 'Segoe UI, Roboto, sans-serif')
        .attr('font-size', '11px').attr('font-weight', '500')
        .attr('fill', '#ECF0F1').text(text);
}

/** Serialize current SVG and send to Python bridge for export. */
function exportSvg() {
    if (!svg) return;
    // Export the whole diagram at full detail, not the current view.
    _resetViewState();
    var svgNode = svg.node();
    var serializer = new XMLSerializer();
    var markup = serializer.serializeToString(svgNode);
    _scheduleViewUpdate(true);
    if (sldBridge) sldBridge.on_svg_exported(markup);
}


// ══════════════════════════════════════════════════════════════════
// Editing
// ══════════════════════════════════════════════════════════════════
//
// The Studio's toolbar mode reaches the page through setEditMode().
//   * Units (generator, battery, electrolyzer): a click on a bar asks
//     Python for a new unit on it.
//   * Bar: a click inside a substation frame (or on a bar) adds a bar to
//     that substation; a click outside every substation, in the whole
//     system's view, asks Python for a new substation, placed on the map.
//   * Transformer, AC/DC and frequency converter: a click on a bar, then
//     on another bar of the same substation (highlighted) joins them.
//   * Line: a click on a bar, then on a bar of another substation with the
//     same voltage and current type (highlighted) joins them.
// The right-click menu of an element is the map's (duplicate, copy and
// paste attributes, delete); a unit's also offers "Move to another bar"
// and a branch's (transformer, converter, line) one "Move end" per end,
// after which a click on a highlighted bar of that end's substation
// reconnects it. Python changes the
// model and sends the new diagram through updateGraph(), which keeps the
// zoom and the open substation.

var _editMode = 'select';
var _PLACE_MODES = { add_generator: true, add_battery: true, add_electrolyzer: true };
// Modes that join two bars: of one substation ('site') or of two ('other').
var _LINK_MODES = { add_transformer: 'site', add_acdc_converter: 'site',
                    add_freq_converter: 'site', add_line: 'other' };
var _MOVABLE = { generator: true, battery: true, electrolyzer: true };
var _BRANCHES = { transformer: true, acdc_converter: true, freq_converter: true,
                  line: true };
var _CTX_TYPES = { generator: true, battery: true, electrolyzer: true, bus: true,
                   transformer: true, acdc_converter: true, freq_converter: true,
                   line: true };
var _ctxTarget = null;     // {type, id, bid, ends} of the open menu
var _moving = null;        // {type, id, fromBar, targets} while the new bar is chosen
var _linking = null;       // {bid, targets} after the first bar of a two-bar mode
var _hintKey = null;

/** Toolbar mode from the Studio: 'select' or an adding mode. */
function setEditMode(mode) {
    _editMode = mode || 'select';
    _moving = null;
    _linking = null;
    _hideCtxMenu();
    _setHint(_modeHint());
    _markTargets();
}

function _isAddMode() {
    return !!(_PLACE_MODES[_editMode] || _LINK_MODES[_editMode] || _editMode === 'add_bus');
}

function _modeHint() {
    return _isAddMode() ? 'web.sld.mode_' + _editMode : null;
}

/** A click on a bar while adding, linking or moving. True when it was used. */
function _onBarEditClick(bid, bl) {
    if (_moving) {
        if (_moving.targets[bid]) {
            if (sldBridge) {
                if (_moving.fromBar) {
                    sldBridge.on_branch_end_moved(_moving.type, _moving.id,
                                                  _moving.fromBar, bl.elementId);
                } else {
                    sldBridge.on_equipment_moved(_moving.type, _moving.id, bl.elementId);
                }
            }
            _endMove();
        }
        return true;            // another bar: keep waiting for a valid one
    }
    if (_LINK_MODES[_editMode]) {
        if (_linking && _linking.targets[bid]) {
            var first = busLayout[_linking.bid];
            if (sldBridge && first) sldBridge.on_connect_bars(_editMode, first.elementId, bl.elementId);
            _endLink();
        } else {
            _startLink(bid);    // the first bar, or a new first bar
        }
        return true;
    }
    if (_editMode === 'add_bus') {
        if (sldBridge) sldBridge.on_add_bar(bl.elementId);
        return true;
    }
    if (_PLACE_MODES[_editMode]) {
        if (sldBridge) sldBridge.on_place_on_bus(_editMode, bl.elementId);
        return true;
    }
    return false;
}

/** A click on empty diagram space while adding. True when it was used. */
function _onBackgroundEditClick(event) {
    if (_linking) { _endLink(); return true; }
    if (_editMode !== 'add_bus') return false;
    if (event.detail > 1) return true;   // a double-click opens, adds once
    var pt = d3.zoomTransform(svg.node()).invert(d3.pointer(event, svg.node()));
    var f = _frameAt(pt[0], pt[1]);
    var anchor = f ? _anchorBar(f.key) : null;
    if (!sldBridge) return true;
    if (anchor) sldBridge.on_add_bar(anchor);
    // Outside every substation: a new one (its place is picked on the map).
    else if (!f && !_site) sldBridge.on_new_substation();
    return true;
}

/** The model id of a bar of the substation ``key``: a new bar goes there. */
function _anchorBar(key) {
    var groups = (currentData && currentData.nodeGroups) || [];
    for (var i = 0; i < groups.length; i++) {
        if (_groupKey(groups[i]) !== key) continue;
        var ids = groups[i].busIds || [];
        for (var j = 0; j < ids.length; j++) {
            if (busLayout[ids[j]]) return busLayout[ids[j]].elementId;
        }
    }
    return null;
}

/** The other bars of the substation (frame) that holds bar ``bid``. */
function _sameSiteBars(bid) {
    var groups = (currentData && currentData.nodeGroups) || [];
    for (var i = 0; i < groups.length; i++) {
        var ids = groups[i].busIds || [];
        if (ids.indexOf(bid) >= 0) {
            return ids.filter(function(b) { return b !== bid && busLayout[b]; });
        }
    }
    return [];
}

/** The substation (frame) of bar ``bid``; a junction bar is its own. */
function _siteKeyOf(bid) {
    var groups = (currentData && currentData.nodeGroups) || [];
    for (var i = 0; i < groups.length; i++) {
        if ((groups[i].busIds || []).indexOf(bid) >= 0) return _groupKey(groups[i]);
    }
    return 'bar:' + bid;
}

/** Same voltage and current type: the two ends of a line. */
function _sameLevel(a, b) {
    var la = busLayout[a], lb = busLayout[b];
    return !!(la && lb) && la.voltageKv === lb.voltageKv && _barType(a) === _barType(b);
}

function _barType(bid) {
    var bl = busLayout[bid];
    return (bl && bl.currentType) === 'DC' ? 'DC' : 'AC';
}

/** Whether a two-bar element of ``mode`` may join bars ``a`` and ``b``:
 *  an AC/DC converter one AC and one DC bar, the others two AC bars. */
function _linkAllowed(mode, a, b) {
    var ta = _barType(a), tb = _barType(b);
    if (mode === 'add_acdc_converter') return ta !== tb;
    return ta === 'AC' && tb === 'AC';
}

function _startLink(bid) {
    var targets = {}, n = 0;
    if (_LINK_MODES[_editMode] === 'other') {
        // A line: the bars of the other substations at this bar's level.
        var site = _siteKeyOf(bid);
        Object.keys(busLayout).forEach(function(b) {
            if (b !== bid && _sameLevel(bid, b) && _siteKeyOf(b) !== site) {
                targets[b] = true; n++;
            }
        });
    } else {
        _sameSiteBars(bid).forEach(function(b) {
            if (_linkAllowed(_editMode, bid, b)) { targets[b] = true; n++; }
        });
    }
    _linking = { bid: bid, targets: targets };
    _setHint(n ? 'web.sld.link_second'
               : (_LINK_MODES[_editMode] === 'other' ? 'web.sld.link_no_target_line'
                                                     : 'web.sld.link_no_target'));
    _markTargets();
}

function _endLink() {
    _linking = null;
    _setHint(_modeHint());
    _markTargets();
}

function _startMove(t) {
    var targets = {};
    _sameSiteBars(t.bid).forEach(function(b) { targets[b] = true; });
    _moving = { type: t.type, id: t.id, targets: targets };
    _setHint('web.sld.mode_move');
    _markTargets();
}

/** The bars end ``endBid`` of a branch may move to: the others of its
 *  substation, of the kind that end needs (a line's: the level of its other
 *  end, or of this end when the other is not drawn), not the branch's other
 *  end. */
function _endTargets(type, endBid, otherBid) {
    var targets = {}, n = 0;
    var ref = busLayout[otherBid] ? otherBid : endBid;
    _sameSiteBars(endBid).forEach(function(b) {
        if (b === otherBid) return;
        var ok = (type === 'line') ? _sameLevel(ref, b)
               : (type === 'acdc_converter') ? _barType(b) === _barType(endBid)
               : _barType(b) === 'AC';
        if (ok) { targets[b] = true; n++; }
    });
    return n ? targets : null;
}

function _startMoveEnd(t, i) {
    var endBid = t.ends[i], other = t.ends[1 - i];
    var targets = _endTargets(t.type, endBid, other);
    if (!targets || !busLayout[endBid]) return;
    _moving = { type: t.type, id: t.id, fromBar: busLayout[endBid].elementId,
                targets: targets };
    _setHint('web.sld.mode_move_end');
    _markTargets();
}

function _endMove() {
    _moving = null;
    _setHint(_linking ? 'web.sld.link_second' : _modeHint());
    _markTargets();
}

/** Cursor for the mode; the first bar of a link; the bars a click may take. */
function _markTargets() {
    if (!svg) return;
    // While linking any bar may be clicked (another first bar), so the
    // cursor stays the placing one; a move takes only the highlighted bars.
    svg.classed('sld-placing', _isAddMode() && !_moving);
    svg.classed('sld-moving', !!_moving);
    var tg = _moving ? _moving.targets : (_linking ? _linking.targets : null);
    Object.keys(busLayout).forEach(function(bid) {
        var e = elementRegistry['bus:' + busLayout[bid].elementId];
        if (!e) return;
        e.group.classed('sld-target', !!(tg && tg[bid]));
        e.group.classed('sld-source', !!(_linking && !_moving && _linking.bid === bid));
    });
}

function _setHint(key) {
    _hintKey = key;
    var el = document.getElementById('sld-hint');
    if (!el) return;
    el.textContent = key ? _t(key) : '';
    el.style.display = key ? 'block' : 'none';
}

function _initCtxMenu() {
    var menu = document.getElementById('sld-ctx-menu');
    if (!menu) return;
    menu.querySelectorAll('[data-action]').forEach(function(item) {
        item.addEventListener('click', function(event) {
            event.stopPropagation();
            if (this.classList.contains('ctx-disabled')) return;
            var t = _ctxTarget, action = this.getAttribute('data-action');
            _hideCtxMenu();
            if (!t) return;
            if (action === 'move') _startMove(t);
            else if (action === 'move-end') _startMoveEnd(t, +this.getAttribute('data-end'));
            else if (sldBridge) sldBridge.on_context_action(action, t.type, t.id);
        });
    });
    document.addEventListener('mousedown', function(event) {
        if (_ctxTarget && !menu.contains(event.target)) _hideCtxMenu();
    });
    // The page's own menu replaces the browser's everywhere in the diagram.
    document.addEventListener('contextmenu', function(event) { event.preventDefault(); });
}

/** ``bid`` is the bar of a unit or a bar; ``ends`` the two bars of a
 *  branch (its menu offers moving each end drawn in this view). */
function _showCtxMenu(type, id, bid, event, ends) {
    event.preventDefault();
    event.stopPropagation();
    if (_moving) _endMove();
    if (_linking) _endLink();
    _hideTooltip();
    var menu = document.getElementById('sld-ctx-menu');
    if (!menu) return;
    _ctxTarget = { type: type, id: id, bid: bid, ends: ends || null };
    var mv = menu.querySelector('[data-action="move"]');
    var canMove = !!_MOVABLE[type] && _sameSiteBars(bid).length > 0;
    mv.style.display = _MOVABLE[type] ? '' : 'none';
    mv.classList.toggle('ctx-disabled', !canMove);
    mv.title = canMove ? '' : _t('web.sld.move_no_other_bar');
    menu.querySelectorAll('[data-action="move-end"]').forEach(function(item) {
        var i = +item.getAttribute('data-end');
        var end = (_BRANCHES[type] && ends) ? ends[i] : null;
        var bl = end ? busLayout[end] : null;
        item.style.display = bl ? '' : 'none';
        if (!bl) return;
        var ok = !!_endTargets(type, end, ends[1 - i]);
        item.textContent = _t('web.sld.ctx_move_end', {name: bl.label});
        item.classList.toggle('ctx-disabled', !ok);
        item.title = ok ? '' : _t('web.sld.move_end_no_bar');
    });
    menu.style.display = 'block';
    var w = menu.offsetWidth, h = menu.offsetHeight;
    var x = event.clientX, y = event.clientY;
    menu.style.left = (x + w > window.innerWidth ? Math.max(0, x - w) : x + 2) + 'px';
    menu.style.top = (y + h > window.innerHeight ? Math.max(0, y - h) : y + 2) + 'px';
}

function _hideCtxMenu() {
    var menu = document.getElementById('sld-ctx-menu');
    if (menu) menu.style.display = 'none';
    _ctxTarget = null;
}

function _groupBars(key) {
    var groups = (currentData && currentData.nodeGroups) || [];
    for (var i = 0; i < groups.length; i++) {
        if (_groupKey(groups[i]) === key) return groups[i].busIds || [];
    }
    return [];
}

/** The key of the group that now holds most of ``bars`` (``key`` if it
 *  still exists, or if no group holds any of them). */
function _followGroup(key, bars) {
    var groups = (currentData && currentData.nodeGroups) || [];
    var best = null, bestN = 0, had = {};
    (bars || []).forEach(function(b) { had[b] = true; });
    for (var i = 0; i < groups.length; i++) {
        var k = _groupKey(groups[i]);
        if (k === key) return key;
        var n = (groups[i].busIds || []).filter(function(b) { return had[b]; }).length;
        if (n > bestN) { best = k; bestN = n; }
    }
    return best || key;
}

/** The diagram after an edit: redrawn at the same zoom, in the same
 *  substation, with the same element selected. */
function updateGraph(jsonStr) {
    var data;
    try { data = JSON.parse(jsonStr); } catch (e) {
        console.error('SLD: bad JSON', e); return;
    }
    var g = data.elkGraph;
    if (!currentLayouted || !diagramBounds || !g || !g.precomputedLayout ||
            !g.children || !g.children.length) {
        layoutAndRender(jsonStr);
        return;
    }
    _showEmpty(false);
    var sel = selectedKey, hadSite = !!_site, sysView = _systemView;
    var siteBars = hadSite ? _groupBars(_site.key) : null;
    currentData = data;
    currentLayouted = g;
    // A substation's key comes from its buses, so a new bar may rename it:
    // the open one is the new group that holds its bars.
    if (hadSite) _site.key = _followGroup(_site.key, siteBars);
    _linking = null;
    _moving = null;
    _rerenderKeepingView();
    _setHint(_modeHint());
    if (hadSite && !_site) {     // the substation is gone: the system's zoom
        fitView(false);
        if (sysView) svg.call(zoomBehavior.transform, sysView);
    }
    if (sel && elementRegistry[sel]) {
        var i = sel.indexOf(':');
        highlightElement(sel.slice(0, i), sel.slice(i + 1));
    }
}


// ══════════════════════════════════════════════════════════════════
// Startup
// ══════════════════════════════════════════════════════════════════

document.addEventListener('DOMContentLoaded', initSld);
