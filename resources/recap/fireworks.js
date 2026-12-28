// Deterministic bursts, sampled on the player's clock so a pause also freezes the sparks.
const festival = (() => {
    const palette = getComputedStyle(document.documentElement);
    const color = (k) => palette.getPropertyValue("--" + k).trim();
    let seed = 10000000;
    const rand = () => (seed = (seed * 16807) % 2147483647) / 2147483647;
    const bursts = [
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
    ].map(([at, x, y, size, key], k) => {
        const n = size > 0.17 ? 116 : 76;
        return {
            at,
            x,
            y,
            size,
            ink: color(key),
            sparks: Array.from({ length: n }, (_, i) => {
                const angle = (i / n) * Math.PI * 2 + rand() * 0.045;
                const r =
                    i % 3 === 0 ? 0.32 + rand() * 0.4 : 0.82 + rand() * 0.22;
                return [
                    r * Math.cos(angle),
                    r * Math.sin(angle),
                    1.05 + rand() * 0.94,
                    rand() * 6,
                    i % 4 === 0 ? color("lemon") : color(key),
                ];
            }),
        };
    });
    let canvas, ctx, W, H, last, ratio;
    function frame(time) {
        const c = document.getElementById("skyshow");
        if (!c) return;
        const w = c.clientWidth,
            h = c.clientHeight,
            d = Math.min(devicePixelRatio, 1.5);
        if (canvas !== c || W !== w || H !== h || d !== ratio) {
            canvas = c;
            W = w;
            H = h;
            ratio = d;
            last = -1;
            c.width = w * d;
            c.height = h * d;
            ctx = c.getContext("2d");
            ctx.scale(d, d);
            ctx.lineCap = "round";
        }
        if (last === time) return;
        last = time;
        const short = W / H > 2.1,
            portrait = W / H < 0.9;
        const unit = Math.min(W * 0.82, H);
        if (!unit) return;
        ctx.clearRect(0, 0, W, H);
        ctx.globalCompositeOperation = "lighter";
        function halo(x, y, r, ink, alpha) {
            let grad = ctx.createRadialGradient(x, y, 0, x, y, r);
            grad.addColorStop(0, ink);
            grad.addColorStop(1, "transparent");
            ctx.globalAlpha = alpha;
            ctx.fillStyle = grad;
            ctx.fillRect(x - r, y - r, r * 2, r * 2);
        }
        function stroke(x, y, x2, y2, width, ink, a) {
            ctx.globalAlpha = a;
            ctx.strokeStyle = ink;
            ctx.lineWidth = width;
            ctx.beginPath();
            ctx.moveTo(x, y);
            ctx.lineTo(x2, y2);
            ctx.stroke();
        }
        const drag = (a) => (1 - Math.exp(-2.85 * a)) * 1.07;
        for (const b of bursts) {
            const t = time - b.at;
            if (t < -0.88 || t > 2.05) continue;
            const x = b.x * W,
                y =
                    H *
                    (portrait
                        ? 0.125 + b.y * 0.34
                        : short
                          ? 0.085 + b.y * 0.72
                          : b.y);
            const r = b.size * unit * (portrait ? 1.03 : 1);
            if (t < 0) {
                for (let j = 0; j < 16; j++) {
                    const a = Math.min(1, (-t + j * 0.016) / 0.88),
                        f = Math.min(1, a + 0.02);
                    const X = (v) => x + (0.5 - b.x) * W * 0.2 * v,
                        Y = (v) => y + (H * 0.68 - y) * v * v;
                    stroke(
                        X(a),
                        Y(a),
                        X(f),
                        Y(f),
                        j === 0 ? 3 : 1.5,
                        b.ink,
                        (1 - j / 16) * 0.92,
                    );
                    if (!j) halo(X(a), Y(a), 10, b.ink, 0.85);
                }
                continue;
            }
            halo(x, y, r * 1.45, b.ink, 0.28 * Math.exp(-t * 1.6));
            halo(x, y, r * 0.26, b.ink, 0.7 * Math.exp(-t * 10));
            for (const [vx, vy, life, phase, ink] of b.sparks) {
                if (t > life) continue;
                const a = Math.max(0, t - 0.21),
                    q = drag(t),
                    p = drag(a);
                const px = x + r * vx * q,
                    py = y + r * (vy * q + 0.24 * t * t);
                const fade =
                    Math.min(1, (life - t) * 1.65) *
                    (0.74 + 0.26 * Math.sin(phase + t * 17));
                stroke(
                    x + r * vx * p,
                    y + r * (vy * p + 0.24 * a * a),
                    px,
                    py,
                    1.65,
                    ink,
                    fade,
                );
                ctx.globalAlpha = fade;
                ctx.fillStyle = ink;
                ctx.fillRect(px - 1, py - 1, 2.3, 2.3);
                if (t > 0.32 && phase > 3)
                    for (let j = 1; j < 6; j++) {
                        const f = Math.max(0, t - 0.07 * j);
                        ctx.globalAlpha = fade * (1 - j / 6) * 0.68;
                        ctx.fillRect(
                            x + r * vx * drag(f),
                            y +
                                r *
                                    (vy * drag(f) +
                                        0.24 * f * f +
                                        0.028 * j * t),
                            1.4,
                            1.4,
                        );
                    }
            }
        }
        ctx.globalAlpha = 1;
    }
    return frame;
})();
