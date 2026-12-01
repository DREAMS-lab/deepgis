/* Recorded field readings (camera keyframe + laser target) for the Earth search page.
   The live picture-in-picture is unchanged. This layer only draws what
   /label/api/field-readings/ returns for the current view: each dot is coloured by
   the view the rover had of the map object, and its popup shows the keyframe label
   under the spectrometer's patch and whether the reading counted as evidence. */
(function () {
    var source = null;
    var timer = null;
    var stopped = false;

    function viewer() {
        return (window.AppState && window.AppState.viewer) || window.viewer || null;
    }

    /* Dot colour = which view the rover had of the map object under the laser; a white
       ring = the reading counted as evidence. */
    var VIEW_COLOURS = {
        top: "#4ade80",
        side: "#fbbf24",
        unknown: "#5eead4",
        face: "#a78bfa",
        under: "#f87171",
        conflict: "#f87171",
        none: "#f87171"
    };
    var VIEW_WORDS = {
        top: "its top, as the overhead image sees it",
        side: "its side",
        unknown: "not known (no hit height)",
        face: "a fence or wall face (no vote)",
        under: "below a canopy or roof (no vote)",
        conflict: "label and hit height disagree (no vote)",
        none: "sky (no vote)"
    };

    function esc(value) {
        return String(value == null ? "" : value).replace(/[&<>"']/g, function (c) {
            return { "&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;", "'": "&#39;" }[c];
        });
    }

    function colourOf(props) {
        if (props.role !== "target") return "#94a3b8";
        if (props.link) return VIEW_COLOURS[props.link.view] || VIEW_COLOURS.unknown;
        return "#64748b";
    }

    /* The info box measures its height once, before the photo has loaded, and then locks it.
       Reserving the frame's real shape (aspect-ratio) keeps the photo from collapsing into a
       strip, and anything past the screen scrolls inside the box. */
    function frameBox(props) {
        if (!props.frame) return "";
        var w = props.frame_w || 640;
        var h = props.frame_h || 480;
        var patch = props.patch || (props.surface && props.surface.patch);
        var html = "<div style=\"position:relative;width:100%;aspect-ratio:" + w + " / " + h +
            ";margin-top:8px\"><img src=\"" + esc(props.frame) +
            "\" alt=\"keyframe\" style=\"position:absolute;left:0;top:0;width:100%;height:100%\">";
        if (patch && patch.length === 3) {
            var d = patch[2];
            var dh = d * w / h;
            html += "<div style=\"position:absolute;box-sizing:border-box;border:2px solid #fde047;" +
                "border-radius:50%;pointer-events:none;left:" + ((patch[0] - d / 2) * 100) +
                "%;top:" + ((patch[1] - dh / 2) * 100) + "%;width:" + (d * 100) + "%;height:" +
                (dh * 100) + "%\"></div>" +
                "<div style=\"position:absolute;width:7px;height:7px;margin:-4px 0 0 -4px;" +
                "border-radius:50%;background:#ef4444;pointer-events:none;left:" + (patch[0] * 100) +
                "%;top:" + (patch[1] * 100) + "%\"></div>";
        }
        return html + "</div><div style=\"color:#94a3b8;font-size:12px;margin-top:4px\">" +
            "Yellow circle: the spectrometer's patch. Red dot: the laser.</div>";
    }

    function tableHtml(pairs) {
        return "<table style=\"width:100%;border-collapse:collapse;font-size:13px;line-height:1.4\">" +
            pairs.map(function (pair) {
                return "<tr><th style=\"text-align:left;font-weight:600;color:#94a3b8;padding:3px 10px 3px 0;" +
                    "white-space:nowrap;vertical-align:top\">" + esc(pair[0]) +
                    "</th><td style=\"padding:3px 0;vertical-align:top\">" + esc(pair[1]) + "</td></tr>";
            }).join("") + "</table>";
    }

    function pairsOf(props) {
        var pairs = [];
        pairs.push(["When", (props.captured || "").replace("T", " ").slice(0, 19) + " UTC"]);
        pairs.push([props.role === "target" ? "Laser" : "Position",
            props.role === "target" && props.range_m != null
                ? props.range_m.toFixed(2) + " m" : "camera only, no laser target"]);
        var s = props.surface;
        if (s) {
            var shares = Object.keys(s.shares || {}).map(function (k) {
                return k + " " + Math.round(100 * s.shares[k]) + "%";
            }).join(", ");
            pairs.push(["Surface", s.label + (shares ? " (" + shares + ")" : "") +
                (s.centre ? "; laser on " + s.centre : "") +
                (s.from ? "; copied from reading " + s.from : "")]);
        } else if (props.frame) {
            pairs.push(["Surface", "not labelled yet"]);
        }
        var k = props.link;
        if (k) {
            pairs.push(["Map object", k.entity + ", now " + k.entity_category +
                (k.entity_score != null ? " " + k.entity_score.toFixed(2) : "") +
                (k.share_on_entity != null ? ", " + Math.round(100 * k.share_on_entity) + "% of the target" : "")]);
            pairs.push(["View", (VIEW_WORDS[k.view] || k.view) + (k.view_by ? ", from the " + k.view_by : "")]);
            pairs.push(["Evidence", k.usable ? "counted" : "not counted: " + (k.why_not || []).join("; ")]);
        } else if (props.unlinked) {
            pairs.push(["Evidence", "not counted: " + props.unlinked]);
        }
        return pairs;
    }

    function describe(props) {
        return "<div>" + tableHtml(pairsOf(props)) + frameBox(props) + "</div>";
    }

    function cardHtml(card) {
        return "<div>" + tableHtml(card.rows || []) + frameBox(card) + "</div>";
    }

    function setDescription(entity, html) {
        if (entity._dgHtml === html) return;
        entity._dgHtml = html;
        entity.description = html;
    }

    /* Wider than the default, and as tall as the screen allows; the frame scrolls past that. */
    function fitBox(reading) {
        var v = viewer();
        var box = v && v.infoBox;
        if (!box) return;
        var el = box._element;
        if (el) {
            el.style.width = reading ? "min(460px, 94vw)" : "";
            el.style.maxWidth = reading ? "94vw" : "";
        }
        if (box.viewModel) {
            box.viewModel.maxHeight = reading ? Math.max(360, window.innerHeight - 120) : 500;
        }
    }

    function openReading(entity) {
        var pk = String(entity.id).slice("reading-".length);
        fetch("/label/api/field-readings/" + pk + "/", { credentials: "same-origin" })
            .then(function (resp) { return resp.ok ? resp.json() : null; })
            .then(function (card) {
                var v = viewer();
                if (!card || !v || v.selectedEntity !== entity) return;
                entity._dgCard = card;
                setDescription(entity, cardHtml(card));
            })
            .catch(function () {});
    }

    function draw(collection) {
        var v = viewer();
        if (!v || !collection || !collection.features) return;
        if (!source) {
            source = new Cesium.CustomDataSource("field-readings");
            v.dataSources.add(source);
        }
        var keep = {};
        collection.features.forEach(function (feature) {
            var coords = feature.geometry && feature.geometry.coordinates;
            var props = feature.properties || {};
            if (!coords) return;
            var id = "reading-" + props.id;
            keep[id] = true;
            var up = Number.isFinite(props.up_m) ? props.up_m : 0;
            var description = describe(props);
            var colour = Cesium.Color.fromCssColorString(colourOf(props));
            var counted = !!(props.link && props.link.usable);
            var existing = source.entities.getById(id);
            var position = Cesium.Cartesian3.fromDegrees(coords[0], coords[1]);
            if (existing) {
                existing.position = position;
                existing.point.color = colour;
                existing.point.outlineWidth = counted ? 2 : 0;
                setDescription(existing, existing._dgCard ? cardHtml(existing._dgCard) : description);
                return;
            }
            source.entities.add({
                id: id,
                name: "Field reading " + props.id,
                position: position,
                description: description,
                point: {
                    pixelSize: props.role === "target" ? 10 : 7,
                    color: colour,
                    outlineColor: Cesium.Color.WHITE,
                    outlineWidth: counted ? 2 : 0,
                    heightReference: Cesium.HeightReference.RELATIVE_TO_GROUND,
                    disableDepthTestDistance: Number.POSITIVE_INFINITY
                },
                properties: { up: up }
            });
            var entity = source.entities.getById(id);
            if (entity) entity._dgHtml = description;
            if (entity && up) entity.position = Cesium.Cartesian3.fromDegrees(coords[0], coords[1], up);
        });
        source.entities.values.slice().forEach(function (entity) {
            if (!keep[entity.id]) source.entities.remove(entity);
        });
    }

    function load() {
        var v = viewer();
        if (!v || stopped) return;
        var rect = v.camera.computeViewRectangle();
        if (!rect) return;
        var west = Cesium.Math.toDegrees(rect.west);
        var south = Cesium.Math.toDegrees(rect.south);
        var east = Cesium.Math.toDegrees(rect.east);
        var north = Cesium.Math.toDegrees(rect.north);
        if (east - west > 3 || north - south > 3) return;
        var query = "south=" + south + "&west=" + west + "&north=" + north + "&east=" + east;
        fetch("/label/api/field-readings/?" + query, { credentials: "same-origin" })
            .then(function (resp) {
                if (resp.status === 401) { stopped = true; return null; }
                if (!resp.ok) return null;
                return resp.json();
            })
            .then(function (body) { if (body) draw(body); })
            .catch(function () {});
    }

    function schedule() {
        if (stopped) return;
        clearTimeout(timer);
        timer = setTimeout(load, 1500);
    }

    function start() {
        var v = viewer();
        if (!v) { setTimeout(start, 1000); return; }
        v.camera.moveEnd.addEventListener(schedule);
        v.selectedEntityChanged.addEventListener(function (entity) {
            var reading = entity && typeof entity.id === "string" && entity.id.indexOf("reading-") === 0;
            fitBox(!!reading);
            if (reading) openReading(entity);
        });
        schedule();
    }

    if (document.readyState === "complete") start();
    else window.addEventListener("load", start);
})();
