/* global createFireworks */
(() => {
    const root = document.body,
        $ = (id) => document.getElementById(id);
    const festival = createFireworks($("skyshow"), document.documentElement, [
        [1.64, 0.16, 0.32, 0.202, "gold"],
        [1.83, 0.83, 0.28, 0.201, "mint"],
        [2.29, 0.28, 0.18, 0.137, "rose"],
        [2.61, 0.72, 0.17, 0.134, "lilac"],
        [3.33, 0.1, 0.24, 0.145, "ice"],
        [3.68, 0.91, 0.36, 0.127, "gold"],
        [4.15, 0.21, 0.33, 0.185, "mint"],
        [4.39, 0.79, 0.29, 0.192, "rose"],
        [5.09, 0.12, 0.22, 0.147, "lilac"],
        [5.47, 0.88, 0.2, 0.158, "ice"],
        [6.15, 0.24, 0.24, 0.14, "rose"],
        [6.38, 0.73, 0.19, 0.15, "mint"],
        [6.93, 0.13, 0.33, 0.211, "gold"],
        [7.12, 0.86, 0.32, 0.225, "gold"],
        [7.65, 0.25, 0.18, 0.107, "ice"],
        [7.78, 0.75, 0.21, 0.114, "rose"],
    ]);
    const slides = [...document.querySelectorAll("main section")],
        track = [...document.querySelectorAll("#track i")],
        jumps = [...document.querySelectorAll(".jump")];
    // Keep the home link for direct visits, external links and recap reloads.
    if (document.referrer) {
        const previous = new URL(document.referrer);
        if (
            previous.origin === location.origin &&
            !/^[/]recap(?:[/]|$)/.test(previous.pathname)
        ) {
            document.querySelector(".actions a").href = previous.href;
        }
    }
    const modal = document.querySelector("dialog[aria-labelledby=chapters]"),
        preview = $("card-preview"),
        motion = matchMedia("(prefers-reduced-motion: reduce)");
    const format = new Intl.NumberFormat(document.documentElement.lang);
    const last = slides.length - 1;
    let index = 0,
        elapsed = 0,
        playing = false,
        still = motion.matches,
        frame,
        startTime;
    const flip = $("flip");
    const revealAt = 5;
    function flipCard() {
        if (flip.disabled) return;
        const focused = document.activeElement === flip;
        flip.disabled = true;
        flip.setAttribute("aria-hidden", "true");
        flip.nextElementSibling.removeAttribute("aria-hidden");
        $("mystery").hidden = true;
        $("identity").hidden = false;
        elapsed = Math.max(elapsed, revealAt * 1000);
        if (focused) $("next").focus({ preventScroll: true });
    }
    if (flip) flip.onclick = () => {
        flipCard();
        paint();
    };
    const length = (s) =>
        ({
            milestone: 10,
            months: 11,
            character: revealAt + 8,
            welcome: 5,
            first: 6,
            announcements: 10,
            persistence: 10,
            rating: 10,
        })[s.dataset.topic] || 8;
    const flakes = document.querySelector(".snow");
    for (let i = 0; i < 46; i++) {
        const flake = document.createElement("i");
        flake.style.left = ((i * 67) % 100) + "%";
        flake.style.animationDuration = 8 + (i % 11) + "s";
        flake.style.animationDelay = -((i * 7) % 18) + "s";
        flakes.append(flake);
    }

    const icons = {
        submissions: "M-77 -55H77V55H-77Z M-42 -24L-14 0L-42 24 M5 24H45",
        streak: "M0 -84Q4 -41 -37 -15L-40 -44Q-99 46 0 78Q97 58 44 -35L32 -4Q27 -62 0 -84Z M-14 36L2 8L15 39",
        problems:
            "M-78 51L-24 -44L0 -10L32 -70L85 51Z M-7 3L-29 43 M17 -39L34 -24L45 -41",
        hardest:
            "M-60 68L-26 -77 M-27 -70Q0 -90 19 -64T75 -58L61 4Q27 5 8 -12T-41 -11",
        return: "M-67 -5A67 67 0 1 1 -44 50 M-83 -26L-66 0L-38 -22 M-20 0L-2 18L34 -21",
        "first-try": "M-57 3L-16 46L63 -38",
        authored:
            "M-61 70L-50 26L45 -69Q60 -79 75 -43L-21 54Z M-50 26L-21 54 M25 -48L54 -19",
        hosted: "M130 292V191H204V115H276V220H350V292Z",
        writing:
            "M-62 -70H45V43L17 70H-62Z M17 70V43H45 M-34 -35H17 M-34 -8H17 M-34 20H3",
        groups: "M-36 70V48A36 36 0 0 1 36 48V70 M-25 -27A25 25 0 1 1 25 -27A25 25 0 1 1 -25 -27 M-50 15L-81 38 M50 15L81 38",
        community:
            "M-77 -26L-27 -70L21 -26L73 -65L50 25L0 72L-77 -26L50 25L21 -26L0 72L-27 -70",
        rated: "M-70 64H70 M-53 32V-4 M-10 32V-32 M36 32V-49 M-75 -24L-28 -66L4 -53L62 -89",
    };
    // Two half-years keep the profile's Monday-first calendar legible on phones.
    // UTC arithmetic here preserves the Vietnam calendar dates from the snapshot.
    function calendar(s, svg, draw, values) {
        const { year, through, less, more, unit, weekdays } = s.dataset;
        const lang = document.documentElement.lang;
        const monthName = new Intl.DateTimeFormat(lang, {
            month: lang.startsWith("vi") ? "2-digit" : "short",
            timeZone: "UTC",
        });
        const fullDate = new Intl.DateTimeFormat(lang, {
            dateStyle: "medium",
            timeZone: "UTC",
        });
        const counts = new Map(values);
        const peak = Math.max(...counts.values());
        const colors = ["mid", "sky", "lake", "teal", "mint"];
        const label = (x, y, value, anchor = "start") =>
            draw(
                "text",
                {
                    x,
                    y,
                    fill: "var(--frost)",
                    "font-size": 16,
                    "text-anchor": anchor,
                },
                value,
            );
        const square = (x, y, level) =>
            draw("rect", {
                x,
                y,
                width: 13,
                height: 13,
                rx: 3,
                fill: "var(--" + colors[level] + ")",
            });
        let start;
        svg.classList.add("calendar");
        svg.setAttribute("viewBox", "0 0 500 350");
        for (let day = 1; day <= Number(through); day++) {
            const date = new Date(Date.UTC(Number(year), 0, day));
            const weekday = (date.getUTCDay() + 6) % 7;
            const top = date.getUTCMonth() < 6 ? 28 : 187;
            if (date.getUTCDate() === 1 && date.getUTCMonth() % 6 === 0) {
                start = day - weekday;
                JSON.parse(weekdays).forEach((name, i) =>
                    label(42, top + 12 + 32 * i, name, "end"),
                );
            }
            const x = 51 + 16 * Math.floor((day - start) / 7);
            if (date.getUTCDate() === 1)
                label(x, top - 9, monthName.format(date));
            const n = counts.get(day) || 0;
            const tile = square(
                x,
                top + 16 * weekday,
                Math.ceil((4 * n) / peak),
            );
            const title = document.createElementNS(svg.namespaceURI, "title");
            title.textContent =
                fullDate.format(date) + " · " + unit + " " + format.format(n);
            tile.append(title);
            if (n === peak) {
                tile.setAttribute("stroke", "var(--gold)");
                tile.setAttribute("stroke-width", 2);
            }
        }
        label(190, 335, less, "end");
        colors.forEach((_, i) => square(202 + i * 20, 323, i));
        label(306, 335, more);
    }

    function art(s) {
        const box = s.querySelector(".art");
        if (!box || box.children.length) return;
        const topic = s.dataset.topic,
            values = JSON.parse(s.dataset.series),
            ns = "http://www.w3.org/2000/svg";
        const svg = document.createElementNS(ns, "svg");
        svg.setAttribute("viewBox", "0 0 480 350");
        svg.setAttribute("aria-hidden", "true");
        box.append(svg);
        function draw(type, attrs, text) {
            const el = document.createElementNS(ns, type);
            for (const [key, v] of Object.entries(attrs))
                el.setAttribute(key, v);
            if (text !== undefined) el.textContent = text;
            svg.append(el);
            return el;
        }
        const color = (k) => "var(--" + k + ")";
        if (topic === "period") {
            // One turn represents a full day. Each winning six-hour interval
            // starts at its local hour, including the one crossing midnight.
            draw("circle", {
                cx: 240,
                cy: 175,
                r: 155,
                fill: color("night"),
                stroke: color("gold"),
                "stroke-width": 3,
            });
            for (let hour = 0; hour < 24; hour++) {
                const transform = "rotate(" + hour * 15 + " 240 175)";
                const active = values.some(
                    (start) => (hour - start + 24) % 24 < 6,
                );
                draw("path", {
                    d: "M240 37V57",
                    transform,
                    stroke: color(active ? "mint" : "sky"),
                    "stroke-width": 20,
                });
                if (hour % 6 === 0)
                    draw(
                        "text",
                        {
                            x: 240 + Math.sin((hour * Math.PI) / 12) * 96,
                            y: 182 - Math.cos((hour * Math.PI) / 12) * 96,
                            fill: color("ice"),
                            "font-size": 19,
                            "text-anchor": "middle",
                        },
                        String(hour).padStart(2, "0"),
                    );
            }
            if (values.length === 1) {
                draw("path", {
                    class: "hand",
                    d: "M240 24L231 40H249Z",
                    fill: color("gold"),
                    "data-angle": (values[0] + 3) * 15,
                });
                const hour = (n) => String(n % 24).padStart(2, "0") + ":00";
                draw(
                    "text",
                    {
                        x: 240,
                        y: 184,
                        fill: color("mint"),
                        "font-size": 24,
                        "text-anchor": "middle",
                    },
                    hour(values[0]) + " – " + hour(values[0] + 6),
                );
            } else {
                draw("circle", {
                    cx: 240,
                    cy: 175,
                    r: 21,
                    fill: color("gold"),
                });
            }
            return;
        }
        if (values.length) {
            svg.classList.add("chart");
            if (topic === "days") {
                calendar(s, svg, draw, values);
            } else if (topic === "months") {
                const max = Math.max(...values);
                values.forEach((v, i) => {
                    const h = (v / max) * 226,
                        x = 20 + 40 * i;
                    draw("rect", {
                        x: x - 12,
                        y: 285 - h,
                        width: 24,
                        height: h,
                        rx: 6,
                        fill: color(v === max ? "gold" : "mint"),
                    });
                    for (const [n, y] of [
                        [i + 1, 320],
                        [v, 270 - h],
                    ])
                        draw(
                            "text",
                            {
                                x,
                                y,
                                "text-anchor": "middle",
                                fill: color("snow"),
                                "font-size": 16,
                            },
                            n,
                        );
                });
            } else {
                const min = Math.min(...values),
                    span = Math.max(...values) - min || 1;
                const points = values.map((v, i) => [
                    values.length === 1
                        ? 240
                        : 26 + (428 * i) / (values.length - 1),
                    270 - (190 * (v - min)) / span,
                ]);
                draw("polyline", {
                    points: points.join(" "),
                    pathLength: 1,
                    "stroke-dasharray": 1,
                    fill: "none",
                    stroke: color("mint"),
                    "stroke-width": 5,
                });
                points.forEach(([x, y], i) => {
                    draw("circle", { cx: x, cy: y, r: 6, fill: color("gold") });
                    if (i === 0 || i === points.length - 1)
                        draw(
                            "text",
                            {
                                x,
                                y: y - 20,
                                fill: color("snow"),
                                "text-anchor": "middle",
                            },
                            values[i],
                        );
                });
            }
            return;
        }
        const d = icons[topic];
        if (!d) return;
        const stroke = color("gold"),
            fill = color("night");
        const outline = {
            stroke,
            fill,
            "stroke-width": 3,
            "stroke-linejoin": "round",
        };
        if (topic === "submissions" || topic === "authored") {
            draw("rect", {
                ...outline,
                x: 40,
                y: 40,
                width: 400,
                height: 270,
                rx: 20,
            });
            for (const [i, key] of ["rose", "gold", "mint"].entries())
                draw("circle", {
                    cx: 70 + i * 22,
                    cy: 66,
                    r: 6,
                    fill: color(key),
                });
            draw("path", {
                d: "M40 91H440",
                stroke: color("ice"),
                "stroke-width": 2,
            });
            if (topic === "authored") {
                for (let y = 115; y < 280; y += 25)
                    draw("path", {
                        d: "M64 " + y + "H416",
                        stroke: color("sky"),
                    });
            }
        } else if (topic === "hosted") {
            for (const x of [94, 386]) {
                draw("path", {
                    d: "M" + x + " 48V302",
                    stroke: color("gold"),
                    "stroke-width": 6,
                });
                draw("path", {
                    d: "M0 0H93L65 28L93 56H0Z",
                    transform:
                        "translate(" +
                        x +
                        " 52) scale(" +
                        (x === 94 ? 1 : -1) +
                        " 1)",
                    fill: color("red"),
                    stroke: color("lemon"),
                    "stroke-width": 3,
                });
            }
            draw("path", { ...outline, d: "M45 292H435L467 318H13Z" });
            draw("path", { ...outline, d: icons.hosted });
            draw("path", {
                d: "M240 45L249 67L275 69L255 86L261 109L240 96L219 109L225 86L205 69L231 67Z",
                fill: color("gold"),
            });
            return;
        } else if (topic === "hardest") {
            draw("path", {
                ...outline,
                d: "M40 306L142 134L176 192L244 83L313 189L341 158L443 306Z",
                fill: color("sky"),
            });
            draw("path", {
                d: "M90 220L142 135L168 179L133 167Z M192 172L244 85L302 175L255 140L230 155Z",
                fill: color("frost"),
            });
            draw("path", {
                d: "M15 306H466",
                stroke: color("snow"),
                "stroke-width": 6,
                "stroke-linecap": "round",
            });
        } else if (topic === "writing" || topic === "return") {
            draw("rect", {
                ...outline,
                x: 105,
                y: 47,
                width: 270,
                height: 256,
                rx: 12,
                transform: "rotate(-11 240 175)",
                fill: color("lake"),
            });
            draw("rect", {
                ...outline,
                x: 105,
                y: 47,
                width: 270,
                height: 256,
                rx: 12,
                transform: "rotate(7 240 175)",
            });
            for (let x = 129; x <= 350; x += 22)
                draw("circle", {
                    cx: x,
                    cy: 66,
                    r: 5,
                    fill: color("ice"),
                    transform: "rotate(7 240 175)",
                });
        } else if (topic === "groups") {
            for (const [x, y, ink] of [
                [131, 200, "ice"],
                [349, 200, "gold"],
                [240, 151, "mint"],
            ]) {
                draw("circle", {
                    ...outline,
                    cx: x,
                    cy: y,
                    r: 89,
                    stroke: color(ink),
                });
                draw("path", {
                    d: icons.groups,
                    transform: "translate(" + x + " " + y + ") scale(.78)",
                    fill: "none",
                    stroke: color(ink),
                    "stroke-width": 10,
                    "stroke-linecap": "round",
                });
            }
            return;
        } else if (topic === "community") {
            draw("circle", { ...outline, cx: 240, cy: 175, r: 107 });
            for (const tilt of [-36, 36]) {
                const transform = "rotate(" + tilt + " 240 175)";
                draw("ellipse", {
                    cx: 240,
                    cy: 175,
                    rx: 196,
                    ry: 85,
                    transform,
                    fill: "none",
                    stroke: color("ice"),
                    "stroke-width": 2,
                });
                draw("circle", {
                    cx: 436,
                    cy: 175,
                    r: 14,
                    transform,
                    fill: color("mint"),
                });
            }
        } else if (
            topic === "problems" ||
            topic === "rated"
        ) {
            draw("path", {
                ...outline,
                d: "M240 18L373 68V162Q371 271 240 332Q109 271 107 162V68Z",
            });
            draw("path", {
                d: "M240 37L356 80V162Q355 255 240 313Q125 255 124 162V80Z",
                stroke: color("ice"),
                fill: "none",
                "stroke-dasharray": "4 5",
                "stroke-width": 2,
            });
        } else {
            draw("circle", {
                cx: 240,
                cy: 175,
                r: 138,
                fill: color("night"),
                "fill-opacity": 0.84,
                stroke: color("gold"),
                "stroke-width": 3,
            });
            draw("circle", {
                cx: 240,
                cy: 175,
                r: 124,
                fill: "none",
                stroke: color("ice"),
                "stroke-dasharray": "2 10",
                "stroke-width": 4,
            });
        }
        draw("path", {
            transform:
                topic === "hardest"
                    ? "translate(263 90) scale(.84)"
                    : "translate(240 175)",
            d,
            pathLength: 1,
            "stroke-dasharray": 1,
            fill: "none",
            stroke: color("accent"),
            "stroke-width": 9,
            "stroke-linecap": "round",
            "stroke-linejoin": "round",
        });
        for (const [x, y] of [
            [102, 78],
            [388, 208],
            [76, 241],
            [347, 47],
        ])
            draw("path", {
                transform: "translate(" + x + " " + y + ")",
                d: "M0 -23Q3 -3 19 0Q3 3 0 23Q-3 3 -19 0Q-3 -3 0 -23",
                fill: color("gold"),
            });
    }
    function reveal(s) {
        s.querySelector("#quiz").hidden = true;
        s.querySelector(".facts").hidden = false;
        s.querySelector(".art").hidden = false;
    }
    function paint() {
        const s = slides[index],
            time = elapsed / 1000;
        track[index].style.transform =
            "scaleX(" +
            (index === last ? 1 : Math.min(1, time / length(s))) +
            ")";
        if (s.dataset.topic === "days") {
            const tiles = s
                .querySelector(".calendar")
                .getElementsByTagName("rect");
            const total = Number(s.dataset.through);
            const end =
                still || (!playing && time === 0)
                    ? total
                    : Math.min(total, Math.floor((time * total) / 3));
            const shown = Number(s.dataset.shown ?? total);
            for (let i = Math.min(shown, end); i < Math.max(shown, end); i++) {
                tiles[i].style.opacity = end < shown ? ".12" : "1";
            }
            if (shown !== end) s.dataset.shown = end;
        }
        const instant = still || (!playing && time === 0);
        const progress = (duration, delay = 0) =>
            instant ? 1 : Math.max(0, Math.min(1, (time - delay) / duration));
        const hand = s.querySelector(".hand");
        if (hand) {
            const angle = Number(hand.dataset.angle) - 360 * (1 - progress(1.8)) ** 3;
            hand.setAttribute("transform", "rotate(" + angle + " 240 175)");
        }
        s.querySelectorAll(".course-dates > div").forEach((row, i) => {
            const part = progress(0.48, i * 0.38);
            row.style.opacity = part;
            row.style.transform = "translateX(" + (part - 1) * 18 + "px)";
        });
        const outline = s.querySelector("[pathLength]");
        if (outline) {
            const offset = 1 - progress(s.dataset.topic === "rating" ? 2 : 1.15);
            if (outline.style.strokeDashoffset !== String(offset))
                outline.style.strokeDashoffset = offset;
        }
        s.querySelectorAll("[data-number]").forEach((count) => {
            const n = Number(count.dataset.number);
            const part = progress(1.15);
            const shown =
                s.dataset.topic === "milestone" &&
                !still &&
                time > 0 &&
                time < 1.64
                    ? n - 1 - Math.floor((1.64 - time) * 6)
                    : Math.round(n * (1 - (1 - part) ** 3));
            const sign = count.dataset.number.startsWith("+") ? "+" : "";
            const text = sign + format.format(shown);
            if (count.textContent !== text) count.textContent = text;
        });
        s.querySelectorAll(".bars progress").forEach((bar, i) => {
            const part = progress(1, Math.min(i, 5) * 0.14);
            const value = Number(bar.dataset.total) * (1 - (1 - part) ** 3);
            if (bar.value !== value) bar.value = value;
        });
        s.querySelectorAll(".trail span").forEach((verdict, i) => {
            const part = progress(0.32, i * 0.42);
            verdict.style.opacity = part;
            verdict.style.transform = "translateY(" + (1 - part) * 12 + "px)";
        });
        if (s.dataset.topic === "character" && time >= revealAt) flipCard();
        if (s.dataset.topic === "milestone")
            festival(still || time === 0 ? 2.3 : time);
        if (s.querySelector("#quiz:not([hidden])") && time >= 6) reveal(s);
    }
    function tick(t) {
        elapsed += Math.max(0, t - startTime);
        startTime = t;
        if (elapsed >= length(slides[index]) * 1000) {
            show(index + 1);
            return;
        }
        paint();
        frame = requestAnimationFrame(tick);
    }
    let idleTimer;
    function showControls() {
        root.removeAttribute("data-idle");
        clearTimeout(idleTimer);
        if (playing) {
            idleTimer = setTimeout(() => root.setAttribute("data-idle", ""), 3000);
        }
    }
    document.addEventListener("pointermove", (event) => {
        if (event.pointerType === "mouse") showControls();
    });
    document.addEventListener("focusin", showControls);
    root.addEventListener("click", (event) => {
        if (event.target.closest("button, a, dialog")) return;
        if (
            playing &&
            event.pointerType === "touch" &&
            !root.hasAttribute("data-idle")
        ) {
            clearTimeout(idleTimer);
            root.setAttribute("data-idle", "");
        } else {
            showControls();
        }
    });

    const music = $("music");
    const soundtrack = $("soundtrack");
    const volume = 0.55;
    const muteKey = "lqdoj.recap.muted";
    let fade;
    try {
        soundtrack.muted = localStorage.getItem(muteKey) === "true";
    } catch {
        // Storage may be unavailable in a private browser.
    }
    function syncMusic() {
        cancelAnimationFrame(fade);
        music.setAttribute("aria-pressed", !soundtrack.muted);
        if (playing && !soundtrack.muted && !soundtrack.ended) {
            soundtrack.volume = volume;
            if (soundtrack.paused) {
                soundtrack.play().catch((error) => {
                    if (error.name === "AbortError") return;
                    // Leave the story playable if audio is blocked.
                    soundtrack.muted = true;
                    music.setAttribute("aria-pressed", "false");
                });
            }
        } else if (index === last && !soundtrack.paused && !soundtrack.muted && !document.hidden) {
            const start = performance.now();
            const initial = soundtrack.volume;
            function fadeOut(now) {
                const remaining = Math.max(0, 1 - (now - start) / 3000);
                soundtrack.volume = initial * remaining;
                if (remaining > 0) fade = requestAnimationFrame(fadeOut);
                else soundtrack.pause();
            }
            fade = requestAnimationFrame(fadeOut);
        } else {
            soundtrack.pause();
        }
    }
    music.onclick = () => {
        soundtrack.muted = !soundtrack.muted;
        try {
            localStorage.setItem(muteKey, String(soundtrack.muted));
        } catch {
            // The toggle still works for this visit.
        }
        syncMusic();
    };
    function setPlaying(active) {
        cancelAnimationFrame(frame);
        const wasPlaying = playing;
        playing = active && index < last;
        if (!playing || !wasPlaying) showControls();
        if (!playing || !wasPlaying) syncMusic();
        root.toggleAttribute("data-paused", !playing);
        $("play").textContent = playing ? "Ⅱ" : "▶";
        $("play").setAttribute(
            "aria-label",
            playing ? $("play").dataset.pause : $("play").dataset.play,
        );
        if (playing) {
            startTime = performance.now();
            frame = requestAnimationFrame(tick);
        }
    }
    function show(i, active = playing) {
        if (i < 0 || i > last) return;
        slides[index].hidden = true;
        jumps[index].removeAttribute("aria-current");
        index = i;
        elapsed = 0;
        const s = slides[i];
        if (s.dataset.topic === "character") {
            flip.disabled = false;
            flip.removeAttribute("aria-hidden");
            flip.nextElementSibling.setAttribute("aria-hidden", "true");
            $("mystery").hidden = false;
            $("identity").hidden = true;
        }
        s.hidden = false;
        root.dataset.topic = s.dataset.topic;
        root.dataset.scene = s.dataset.scene;
        document.querySelector(".landscape").style.backgroundImage =
            'url("' + s.dataset.image + '")';
        if (slides[i + 1]) {
            const next = new Image();
            next.src = slides[i + 1].dataset.image;
        }
        $("skyshow").hidden = s.dataset.topic !== "milestone";
        document.querySelector("main").scrollTop = 0;
        $("prev").disabled = i === 0;
        $("next").disabled = i === last;
        $("play").disabled = i === last;
        $("position").textContent = i + 1 + " / " + slides.length;
        $("label").textContent = s.querySelector(".chapter").dataset.label;
        jumps[i].setAttribute("aria-current", "step");
        track.forEach(
            (bar, n) =>
                (bar.style.transform = n < i ? "scaleX(1)" : "scaleX(0)"),
        );
        art(s);
        if (s.querySelector("#quiz")) {
            $("quiz").hidden = false;
            $("correct").hidden = $("miss").hidden = true;
            s.querySelector(".art").hidden = true;
            s.querySelector(".facts").hidden = true;
            $("quiz").onclick = (e) => {
                if (e.target.tagName !== "BUTTON") return;
                reveal(s);
                const answer = e.target.dataset.correct;
                if (answer)
                    $(answer === "1" ? "correct" : "miss").hidden = false;
                elapsed = 6000;
                paint();
                $("next").focus();
            };
        }
        setPlaying(active);
        paint();
    }
    function motionState(reduce) {
        still = reduce;
        root.toggleAttribute("data-still", still);
        $("motion").setAttribute("aria-pressed", !still);
        paint();
    }
    document.querySelector("main").addEventListener("click", (event) => {
        if (event.target.closest("a.detail")) setPlaying(false);
    });
    if (preview) {
        let resume = false;
        document.querySelectorAll(".enlarge").forEach((button) => {
            button.onclick = () => {
                resume = playing;
                setPlaying(false);
                preview.showModal();
            };
        });
        preview.onclick = (event) => {
            if (event.target === preview) preview.close();
        };
        preview.onclose = () => {
            if (resume && !document.hidden) setPlaying(true);
        };
    }
    $("motion").onclick = () => motionState(!still);
    motion.addEventListener("change", (e) => motionState(e.matches));
    $("start").onclick = () => show(1, true);
    $("replay").onclick = () => {
        soundtrack.currentTime = 0;
        show(0, true);
    };
    $("prev").onclick = () => show(index - 1);
    $("next").onclick = () => show(index + 1);
    $("play").onclick = () => setPlaying(!playing);
    $("menu").onclick = () => {
        setPlaying(false);
        modal.showModal();
        jumps[index].scrollIntoView({ block: "center" });
    };
    jumps.forEach(
        (el, i) =>
            (el.onclick = () => {
                modal.close();
                show(i, false);
            }),
    );
    document.addEventListener("visibilitychange", () => {
        if (document.hidden) setPlaying(false);
    });
    document.addEventListener("keydown", (e) => {
        showControls();
        if (modal.open || preview?.open || e.altKey || e.ctrlKey || e.metaKey) return;
        if (e.key === "ArrowRight") show(index + 1);
        if (e.key === "ArrowLeft") show(index - 1);
        if (e.code === "Space" && !e.target.closest("button,a")) {
            e.preventDefault();
            setPlaying(!playing);
        }
    });
    let touch;
    root.addEventListener("touchstart", (e) => (touch = e.touches[0]), {
        passive: true,
    });
    root.addEventListener("touchend", (e) => {
        if (!touch || modal.open || preview?.open) return;
        const dx = e.changedTouches[0].clientX - touch.clientX,
            dy = e.changedTouches[0].clientY - touch.clientY;
        if (Math.abs(dx) > 52 && Math.abs(dx) > Math.abs(dy) * 1.6)
            show(index - Math.sign(dx));
        touch = null;
    });
    motionState(still);
    show(0);
})();

// Export only the public card rendered by the server. No account or slide lookup.
(() => {
    const image = document.getElementById("card-frame");
    if (!image) return;
    const download = document.getElementById("download"),
        share = document.getElementById("share"),
        notice = document.getElementById("notice");
    const [canvas, farewell] = document.querySelectorAll(".portrait canvas");
    const card = JSON.parse(image.dataset.card);

    async function poster() {
        await Promise.all([image.decode(), document.fonts.load("48px Wrapped")]);
        const ctx = canvas.getContext("2d");
        const palette = getComputedStyle(document.documentElement);
        const color = (k) => palette.getPropertyValue("--" + k).trim();
        const middle = canvas.width / 2;
        function text(value, y, size, ink, x = middle, width = 950, tracking = 0) {
            ctx.textAlign = "center";
            ctx.letterSpacing = tracking + "px";
            ctx.font = size + "px Wrapped";
            while (ctx.measureText(value).width > width * 1.07 && size > 30) {
                ctx.font = --size + "px Wrapped";
            }
            ctx.fillStyle = ink;
            ctx.fillText(value, x, y, width);
        }
        ctx.drawImage(image, 0, 0, canvas.width, canvas.height);
        text(card.title, 963, 103, color("lemon"), middle, 979, -2);
        text(card.second.toUpperCase(), 1023, 33, color("lilac"), middle, 948, 12);
        text(card.ability.toUpperCase(), 1165, 39, color("gold"), middle, 939, 3);
        text(card.passive, 1221, 39, color("snow"));

        const statsY = card.username ? 1322 : 1362;
        if (card.stats.length === 2) {
            ctx.fillStyle = color("gold");
            ctx.fillRect(middle - 1.5, statsY - 76, 3, 119);
        } else if (!card.stats.length) {
            text("✦  ✧  ✦", statsY + 8, 52, color("gold"));
        }
        card.stats.forEach(([label, value], i) => {
            const x = card.stats.length === 1 ? middle : i ? 766 : 284;
            text(value, statsY, card.username ? 96 : 116, color("mint"), x, 422);
            text(label, statsY + 48, 38, color("snow"), x, 429);
        });

        if (card.username) {
            // Frame the signature inside the lower border, clear of the artwork.
            ctx.font = "48px Wrapped";
            ctx.letterSpacing = "0px";
            const half = Math.min(405, Math.max(132, ctx.measureText(card.username).width / 2 + 42));
            const dark = image.matches(".rate-newbie, .rate-amateur, .rate-master") &&
                !image.classList.contains("admin");
            ctx.beginPath();
            for (const side of [-1, 1]) {
                const edge = middle + side * half;
                ctx.lineTo(edge - side * 25, 1428 + side * 35);
                ctx.lineTo(edge, 1428);
                ctx.lineTo(edge - side * 25, 1428 - side * 35);
            }
            ctx.closePath();
            ctx.fillStyle = color(dark ? "night" : "lemon");
            ctx.fill();
            ctx.strokeStyle = color("gold");
            ctx.lineWidth = 3;
            ctx.stroke();
            text(card.username, 1444, 48, getComputedStyle(image).color, middle, half * 2 - 72);
        }
        farewell.getContext("2d").drawImage(canvas, 0, 0);
        const blob = await new Promise((resolve) =>
            canvas.toBlob(resolve, "image/png"),
        );
        if (!blob) throw Error();
        // Keep the native image context menu, including Save and Copy Image.
        const preview = document.querySelector("#card-preview img");
        preview.src = URL.createObjectURL(blob);
        document.querySelectorAll(".enlarge").forEach((button) => {
            button.hidden = false;
        });
        return new File([blob], "LQDOJ-Wrapped-2026.png", {
            type: "image/png",
        });
    }
    // Prepare before the tap so native sharing retains user activation.
    let cached;
    function prepare() {
        return poster().catch(() => {
            notice.hidden = false;
            cached = null;
            return null;
        });
    }
    cached = prepare();
    const saveError = notice.textContent;
    async function save(native) {
        notice.textContent = saveError;
        notice.hidden = true;
        try {
            const file = await (cached || (cached = prepare()));
            if (!file) return;
            if (
                native &&
                navigator.share &&
                navigator.canShare?.({ files: [file] })
            ) {
                await navigator.share({ files: [file] });
                return;
            }
            const link = document.createElement("a");
            link.href = URL.createObjectURL(file);
            link.download = file.name;
            link.click();
            setTimeout(() => URL.revokeObjectURL(link.href), 30000);
        } catch (err) {
            if (err.name !== "AbortError") notice.hidden = false;
        }
    }
    const copy = document.getElementById("copy-card");
    if (
        navigator.clipboard?.write &&
        window.ClipboardItem &&
        (!ClipboardItem.supports || ClipboardItem.supports("image/png"))
    ) {
        const label = copy.textContent;
        let reset;
        copy.hidden = false;
        copy.onclick = async () => {
            clearTimeout(reset);
            notice.hidden = true;
            try {
                const png = (cached || (cached = prepare())).then((file) => {
                    if (!file) throw Error();
                    return file;
                });
                await navigator.clipboard.write([
                    new ClipboardItem({ "image/png": png }),
                ]);
                copy.textContent = copy.dataset.success;
            } catch {
                notice.textContent = copy.dataset.error;
                notice.hidden = false;
            }
            reset = setTimeout(() => {
                copy.textContent = label;
            }, 2200);
        };
    }
    download.onclick = () => save(false);
    share.onclick = () => save(true);
    share.hidden =
        !navigator.share ||
        !navigator.canShare?.({
            files: [new File([""], "card.png", { type: "image/png" })],
        });
})();
