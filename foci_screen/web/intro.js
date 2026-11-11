/* The earth, drawn in ASCII, twice over.

   1. The first-load intro: the earth turns for two seconds, then a ripple of
      characters spreads out from it and uncovers the page, header and all.
      Once per browser tab (sessionStorage), never for a reader whose device
      asks for reduced motion, and a key, click, touch or scroll ends it at
      once. It is drawn on a canvas over the page while the page loads
      underneath, so it holds nothing up. ?intro in the address plays it
      again; ?intro=1.5 stops it at 1.5 seconds, to look at one frame.

   2. ContractGlobe.mount(element): the same earth, turning for as long as the
      element is on the page (the welcome page's centrepiece), in the page's
      own colours. With reduced motion it is drawn once and stands still.

   Loaded from <head>, before the page is drawn, so the page never shows for a
   moment before the intro covers it. */
(function () {
  "use strict";

  var FONT = 'ui-monospace, SFMono-Regular, "SF Mono", Menlo, Consolas, "Liberation Mono", monospace';
  var LAND_RAMP = "-=+*#%@";
  var WAVE_RAMP = ".:-=+*#%@";
  var AMBER = "200,162,74";
  var TILT = 0.36;                 // the axis leans toward the viewer: north is visible
  var LIGHT = norm([-0.35, -0.3, 0.9]);
  var reduce = false;
  try { reduce = window.matchMedia("(prefers-reduced-motion: reduce)").matches; } catch (e) { /* old browser */ }

  // ------------------------------------------------------------ the land
  // Coastlines as [lon, lat, lon, lat, ...], drawn by hand at a few degrees:
  // the globe is about sixty characters across, so finer is not seen.
  var LAND = [
    [-166, 68, -156, 71, -141, 70, -125, 70, -110, 68, -95, 70, -85, 69, -82, 66, -88, 64,
     -94, 60, -88, 56, -82, 52, -79, 55, -78, 62, -70, 61, -64, 59, -57, 53, -60, 48, -66, 45,
     -70, 42, -74, 40, -76, 37, -76, 35, -81, 31, -80, 26, -82, 26, -83, 29, -88, 30, -94, 29.5,
     -97, 27, -97, 21, -94, 18, -91, 19, -87, 21, -88, 16, -83, 15, -83, 10, -78, 8, -81, 7.5,
     -86, 11, -92, 14, -97, 16, -105, 20, -107, 24, -112, 29, -114.5, 31.5, -112, 27, -110, 23,
     -112, 25, -115, 29, -117, 32.5, -121, 35, -124, 40, -124, 47, -125, 50, -130, 54.5,
     -136, 58, -146, 60.5, -152, 58, -158, 56, -163, 55, -160, 59, -165, 62, -165, 65],
    [-77, 8, -72, 12, -62, 10.5, -57, 6, -51, 4, -50, 0, -44, -2.5, -35, -5.5, -35, -9, -39, -14,
     -40, -21, -44.5, -23, -48.5, -27, -53, -33.5, -57.5, -35, -57.5, -38, -62, -39, -65, -41,
     -66, -45, -68, -50, -69, -55, -72, -54, -75, -50, -74, -43, -73.5, -37, -71.5, -30,
     -70.3, -18.5, -76, -14, -79.5, -7, -81, -4.5, -80, 0, -78.5, 2, -77.5, 6],
    [-44, 60, -50, 62, -53, 66, -55, 71, -58, 75.5, -68, 77.5, -72, 78.5, -63, 81, -45, 83,
     -25, 83, -18, 80, -19, 75, -23, 70, -30, 68, -38, 65.5, -43, 61],
    [-62, 66.5, -65, 62, -72, 63, -78, 64.5, -78, 68, -86, 70.5, -88, 73, -80, 73.7, -71, 71, -66, 69],
    [-92, 77, -80, 76.5, -72, 78, -62, 81.5, -72, 83, -90, 82],
    [-125, 71.5, -112, 70, -102, 68.5, -101, 71, -108, 73.5, -117, 73, -124, 74.5],
    [-24, 65.5, -22, 63.8, -18, 63.4, -14, 64.4, -14, 65.5, -16, 66.5, -22, 66.4],
    [-5.7, 50, 1.5, 51, 1.7, 52.7, 0, 53.5, -1.6, 55.5, -2, 57, -3.5, 58.6, -5, 58.6, -6, 57,
     -5, 55, -3, 54.5, -4.5, 53.3, -5.2, 51.7],
    [-10, 51.6, -6, 52, -6, 54, -7.5, 55.3, -10, 54.2],
    [-85, 21.9, -80.5, 23.2, -77.2, 21.7, -74.2, 20.2, -77.7, 19.9, -80.5, 21.6],
    [-74.4, 18.4, -72.7, 19.9, -68.3, 18.6, -71, 18.2],
    [-9.5, 37, -9, 43, -1.5, 43.5, -1.2, 46, -4.5, 48.5, 1.5, 50, 4, 51.7, 7, 53.6, 8.5, 55.5,
     8.2, 57, 10.5, 57.7, 10, 55, 14, 54, 21, 55, 21.5, 57.5, 24, 57.4, 23.5, 59.2, 28.5, 59.8,
     23, 60.6, 21.5, 63, 25, 65, 22, 65.7, 18.5, 63, 17.5, 60.5, 18.5, 59.5, 16.5, 57, 14.2, 55.5,
     12.5, 56.5, 11.5, 58.5, 10.5, 59.3, 8, 58.1, 5.5, 58.9, 5, 62, 10, 64, 13, 66.5, 16, 68.5,
     20, 70, 26, 71, 31, 70.3, 36, 69, 41, 67.5, 38.5, 66, 34.5, 64.6, 40, 64.6, 44, 66.5,
     44, 68.5, 54, 68.5, 60, 69, 68, 72.5, 73, 72.8, 80, 73.5, 87, 75, 98, 76.5, 104, 77.7,
     113, 76, 113, 73.6, 125, 73.5, 131, 71, 140, 71.5, 150, 71.6, 160, 70.5, 170, 70, 180, 69,
     180, 65, 175, 62, 170, 60, 163, 59, 163, 57.5, 162, 54.5, 158.5, 52, 156.5, 51, 156, 56,
     158, 58, 161, 60.5, 164, 62.5, 157, 61.5, 154, 59.3, 143, 59.3, 137.5, 55, 140.5, 53.5,
     141, 49, 138.5, 46.5, 133, 42.8, 129.5, 41, 129.3, 35.5, 126.5, 34.5, 126.5, 37.5, 125, 38.5,
     121.5, 40.8, 121.5, 37.5, 120.5, 36, 119, 34.8, 121.8, 31, 121.8, 29, 119.6, 25.9, 117, 23.5,
     114, 22.3, 110.5, 20.5, 108.5, 21.6, 106, 19.5, 106.7, 17.3, 109.3, 13, 107, 10.4, 104.8, 8.6,
     102.5, 12, 100.2, 13.5, 99.2, 10.8, 100.4, 7.3, 103.4, 4.8, 104.2, 1.4, 101.3, 2.9, 98.5, 8.2,
     98.5, 13, 97.6, 16.5, 94.3, 16, 94, 19.5, 92, 21.5, 90.5, 22.4, 87, 21.5, 85, 19.3, 82.4, 17,
     80.3, 15.9, 80, 10.3, 77.5, 8, 76.5, 9, 74.5, 13.5, 72.8, 19, 72.6, 21.4, 70.5, 20.9,
     68.5, 23.6, 66.5, 25.4, 61.5, 25.1, 57.3, 25.9, 56.5, 27.1, 54.5, 26.5, 51.5, 27.9, 50, 30.1,
     48, 30, 48.4, 28.5, 50, 26, 51.5, 24.6, 54, 24.1, 56, 24.9, 56.4, 26.4, 56.8, 24.2, 58.7, 23.6,
     59.8, 22.3, 57.7, 19, 55.3, 17.2, 52.2, 15.6, 48.7, 14, 43.5, 12.6, 42.7, 16, 41, 18.6,
     39.1, 21.3, 38.3, 23.8, 37, 25.5, 35, 28, 34.9, 29.5, 34.3, 31.2, 35.5, 34, 36, 36, 34, 36.2,
     30.5, 36.7, 27.5, 37, 26.3, 38.2, 26.6, 40.9, 24, 40.8, 23, 40.2, 24, 38, 22.4, 36.5,
     21.1, 37.9, 20, 39.8, 19.4, 41.8, 16, 43.5, 13.6, 45.7, 12.3, 45.4, 13.5, 43.6, 16, 41.7,
     18.5, 40.2, 16.5, 38.9, 15.7, 38, 15.9, 39.6, 13.7, 41.2, 12, 41.8, 10.2, 43.9, 8.8, 44.4,
     6.6, 43.1, 3.1, 43.1, 3.2, 42, 0.9, 41, 0, 39.9, -0.7, 37.6, -2.1, 36.7, -5.6, 36, -8.9, 37],
    [-5.8, 35.8, -1, 35.2, 3, 36.8, 10, 37.3, 11, 35.5, 10.2, 34.2, 11.5, 33, 15.5, 32, 19.5, 30.5,
     21, 32.8, 25, 31.7, 29, 30.9, 32.3, 31.3, 32.5, 29.9, 33.5, 27.5, 35.5, 23.9, 37.2, 21,
     38.5, 18, 39.7, 15.5, 41.5, 13.5, 43.3, 12.4, 44.5, 10.4, 51, 11.9, 51.2, 10.4, 49, 6.3,
     47.5, 4.5, 44, 1.2, 41.5, -1.8, 40, -3, 39.2, -4.7, 38.9, -6.8, 39.6, -10, 40.5, -10.5,
     40.6, -14.5, 39, -17, 35.3, -22.2, 35.5, -24, 32.8, -25.9, 32.4, -28.6, 30, -31.3,
     27.5, -33.3, 25.5, -34, 22.5, -34, 20, -34.8, 18.4, -34, 17.9, -31.5, 16.5, -28.6,
     15.2, -27, 14.5, -23, 12, -18, 11.8, -16.5, 13.6, -12, 13, -8.5, 12.2, -6, 9.2, -1, 9.5, 1,
     9.8, 3, 8.5, 4.5, 6, 4.3, 3, 6.3, 1.2, 6.1, -2, 4.7, -4.6, 5.2, -7.5, 4.4, -9.3, 5.5,
     -11.4, 6.9, -13.2, 8.9, -15, 10.9, -16.7, 12.4, -17.5, 14.7, -16.1, 18.5, -16.5, 19.6,
     -17, 21, -15.8, 23.7, -13, 27.6, -9.8, 29.6, -9.6, 31.5, -6.8, 34.1],
    [44, -25, 47, -25.2, 49.5, -17, 50.4, -15.7, 49.3, -12, 47, -14, 44.3, -17, 43.3, -21.8],
    [79.8, 8, 80.2, 9.8, 81.8, 7.5, 81.2, 6.2, 80, 6],
    [130, 31.2, 131.5, 31.4, 132, 33.8, 135, 33.6, 136.9, 34.3, 139.8, 35, 140.8, 35.7, 141, 38.3,
     142, 39.5, 141.4, 41.4, 140, 40.5, 139.7, 38.5, 138.5, 37.5, 136.8, 37.3, 135.5, 35.6,
     133, 35.5, 131, 34.4],
    [140, 41.5, 141.5, 42.5, 143.5, 42, 145.5, 43.3, 145, 44.3, 141.8, 45.4, 141.3, 43.2],
    [142, 46, 144.7, 48.8, 143.3, 51, 143, 54.3, 141.7, 51, 142, 48.5],
    [120, 18.5, 122.2, 18.5, 121.5, 14, 124, 12.5, 126, 9.5, 125.5, 6.9, 122, 7, 123.5, 9.5,
     122.5, 10.8, 120.6, 14.5, 119.8, 16.3],
    [95.3, 5.6, 97.5, 5.2, 100.4, 2.3, 104, -1, 106, -3, 105.8, -5.8, 104.5, -5.9, 102.3, -4,
     100.9, -1.2, 99, 1.6, 97.5, 2.5],
    [105.2, -6.8, 108.3, -6.3, 112.6, -6.9, 114.5, -7.8, 114.4, -8.7, 111, -8.2, 106.4, -7.4],
    [109, 1.5, 113, 3.2, 115.5, 5.2, 117, 7, 119.2, 5.4, 117.9, 1.4, 118.4, -0.9, 116.2, -3.9,
     114.5, -4.1, 110.2, -2.9, 109.6, -0.7],
    [131, -1, 134, -1, 138, -1.6, 141, -2.6, 145, -4.5, 147.6, -6.1, 150, -10.4, 147, -10.1,
     145, -7.9, 142, -9.2, 138.4, -8.4, 137.6, -5.2, 135, -4.2, 132, -2.2],
    [113.5, -22, 113.9, -26.5, 115, -30, 115, -34, 118, -35, 123, -34, 126, -32.2, 131, -31.5,
     134.2, -32.6, 135.6, -34.8, 138, -35, 139.6, -37, 141, -38.3, 144, -38.4, 146.3, -39,
     148, -37.8, 150, -37.5, 150.6, -35.2, 151.4, -33.5, 152.5, -32, 153.6, -28.5, 153, -25.5,
     150.8, -22.5, 149, -20.5, 146.3, -19, 145.3, -15, 143.5, -14, 142.5, -10.7, 141.5, -12.7,
     141.6, -17, 140, -17.7, 137, -16, 135.9, -14.5, 136.9, -12.2, 132.6, -11.5, 131, -12.2,
     129.6, -14.9, 128, -15, 126.6, -14, 124.4, -16.3, 122.2, -18, 121, -19.6, 118.8, -20.3,
     116.7, -20.6, 114.6, -21.8],
    [144.6, -40.7, 148.3, -40.9, 148.2, -43.2, 146.8, -43.6, 145.2, -42.2],
    [172.7, -34.4, 175.9, -37.4, 178.5, -37.7, 177, -39.3, 174.8, -41.4, 174.6, -39.6, 173.8, -39.1],
    [172.6, -40.5, 174.3, -41.7, 171.2, -44.4, 169.3, -46.6, 166.5, -46.1, 167.8, -44.5, 172, -41],
    [11, 78.5, 15, 79.7, 21, 80, 27, 80.1, 22, 78.2, 16.5, 76.6, 14, 77.6],
    [52, 71.5, 57, 70.6, 61, 75.5, 68, 76.5, 66, 75.8, 58.5, 74.2, 53.5, 73.2]
  ];

  // The United States, which the welcome page's globe draws in amber: the
  // lower 48 (the 49th parallel and the Great Lakes to the north, the Rio
  // Grande and the desert line to the south) and Alaska. Its coasts come from
  // LAND above; this only says which land is American.
  var US = [
    [-124.8, 49, -95.2, 49, -89.5, 48, -84.5, 46.5, -82.5, 45.3, -82.5, 42, -79, 42.8,
     -79, 43.4, -76.5, 44.2, -74.8, 45, -71.5, 45, -69.2, 47.4, -67.8, 47.1, -66.5, 44.5,
     -60, 40, -75, 30, -80, 23, -82, 24, -90, 28, -97, 25.8, -99.5, 27.5, -101.4, 29.8,
     -103.3, 28.9, -104.6, 29.7, -106.5, 31.8, -108.2, 31.3, -111, 31.3, -114.8, 32.5,
     -117.1, 32.5, -126, 32, -126, 49],
    [-141, 69.8, -141, 60.3, -137, 59, -133, 57, -130, 55, -128, 50, -150, 50,
     -175, 51, -170, 60, -169, 66, -168, 72, -141, 72]
  ];

  // Land or sea for every 2 degrees, worked out once, when first needed:
  // 0 sea, 1 land, 2 American land.
  var MASK_W = 180, MASK_H = 90;
  var mask = null;

  function inside(lon, lat, ring) {
    var hit = false;
    for (var i = 0, j = ring.length - 2; i < ring.length; j = i, i += 2) {
      var xi = ring[i], yi = ring[i + 1], xj = ring[j], yj = ring[j + 1];
      if ((yi > lat) !== (yj > lat) && lon < (xj - xi) * (lat - yi) / (yj - yi) + xi) hit = !hit;
    }
    return hit;
  }

  function buildMask() {
    if (mask) return;
    var boxes = LAND.map(function (ring) {
      var b = [180, 90, -180, -90];
      for (var i = 0; i < ring.length; i += 2) {
        b[0] = Math.min(b[0], ring[i]); b[1] = Math.min(b[1], ring[i + 1]);
        b[2] = Math.max(b[2], ring[i]); b[3] = Math.max(b[3], ring[i + 1]);
      }
      return b;
    });
    mask = new Uint8Array(MASK_W * MASK_H);
    for (var y = 0; y < MASK_H; y++) {
      var lat = 90 - (y + 0.5) * 2;
      for (var x = 0; x < MASK_W; x++) {
        var lon = -180 + (x + 0.5) * 2;
        var land = lat < -66;                       // Antarctica
        for (var k = 0; !land && k < LAND.length; k++) {
          var b = boxes[k];
          if (lon >= b[0] && lon <= b[2] && lat >= b[1] && lat <= b[3]) land = inside(lon, lat, LAND[k]);
        }
        var american = land && US.some(function (ring) { return inside(lon, lat, ring); });
        mask[y * MASK_W + x] = american ? 2 : land ? 1 : 0;
      }
    }
  }

  function maskAt(lon, lat) {
    lon = ((lon + 180) % 360 + 360) % 360;          // 0..360 from 180°W
    var x = Math.min(MASK_W - 1, Math.floor(lon / 2));
    var y = Math.min(MASK_H - 1, Math.max(0, Math.floor((90 - lat) / 2)));
    return mask[y * MASK_W + x];
  }

  function norm(v) {
    var l = Math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2]);
    return [v[0] / l, v[1] / l, v[2] / l];
  }

  function rand(seed) {                          // the same value for the same seed
    var x = Math.sin(seed) * 43758.5453;
    return x - Math.floor(x);
  }

  // ------------------------------------------------------------ drawing
  // A canvas with a character grid: `cw` wide, `lh` high, fixed to its corner
  // so the globe and the ripple share their columns.
  function surface(canvas, width, height, fontPx) {
    var ctx = canvas.getContext("2d");
    if (!ctx) return null;
    var dpr = Math.min(window.devicePixelRatio || 1, 2);
    canvas.width = Math.max(1, Math.round(width * dpr));
    canvas.height = Math.max(1, Math.round(height * dpr));
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.font = fontPx + "px " + FONT;
    ctx.textBaseline = "top";
    return {ctx: ctx, W: width, H: height, cw: ctx.measureText("M").width || fontPx * 0.6,
            lh: Math.round(fontPx * 1.15)};
  }

  function cell(s, col, row, ch, rgb, alpha) {
    if (alpha <= 0.01) return;
    s.ctx.fillStyle = "rgba(" + rgb + "," + Math.min(1, alpha).toFixed(3) + ")";
    s.ctx.fillText(ch, col * s.cw, row * s.lh);
  }

  // The earth, centred at (cx, cy), radius R, the longitude `spin` facing the
  // reader. `ink`: {land, sea, rim} as "r,g,b", and `us`, if given, for
  // American land.
  function drawGlobe(s, cx, cy, R, spin, fade, ink) {
    var cosT = Math.cos(TILT), sinT = Math.sin(TILT);
    var c0 = Math.floor((cx - R * 1.12) / s.cw), c1 = Math.ceil((cx + R * 1.12) / s.cw);
    var r0 = Math.floor((cy - R * 1.12) / s.lh), r1 = Math.ceil((cy + R * 1.12) / s.lh);
    for (var row = r0; row <= r1; row++) {
      var ny = ((row + 0.5) * s.lh - cy) / R;
      for (var col = c0; col <= c1; col++) {
        var nx = ((col + 0.5) * s.cw - cx) / R;
        var d2 = nx * nx + ny * ny;
        if (d2 > 1) {
          if (d2 < 1.2 && (row + col) % 2 === 0) cell(s, col, row, ".", ink.rim, fade * 0.5 * (1.2 - d2) / 0.2);
          continue;
        }
        var nz = Math.sqrt(1 - d2);
        var y2 = ny * cosT - nz * sinT, z2 = ny * sinT + nz * cosT;
        var lat = -Math.asin(Math.max(-1, Math.min(1, y2))) * 180 / Math.PI;
        var lon = Math.atan2(nx, z2) * 180 / Math.PI + spin;
        var lit = Math.max(0, nx * LIGHT[0] + ny * LIGHT[1] + nz * LIGHT[2]);
        var here = maskAt(lon, lat);
        if (here) {
          // Texture that turns with the land, so a coast reads as a coast and
          // not a lit blob: each 2-degree square has its own grain.
          var grain = rand(Math.floor(lon / 2) * 57 + Math.floor(lat / 2) * 131) - 0.5;
          var i = Math.max(0, Math.min(LAND_RAMP.length - 1,
                                       Math.round(lit * 0.8 * (LAND_RAMP.length - 1) + grain * 2.2)));
          cell(s, col, row, LAND_RAMP[i], here === 2 && ink.us ? ink.us : ink.land,
               fade * (0.4 + 0.6 * lit));
        } else if (lit > 0.08) {
          cell(s, col, row, lit > 0.7 ? ":" : ".", ink.sea, fade * (0.15 + 0.4 * lit));
        }
        if (d2 > 0.9 && (row * 7 + col) % 3 === 0) cell(s, col, row, "'", ink.rim, fade * 0.35);
      }
    }
  }

  function rgbOf(value, fallback) {
    var hex = String(value || "").trim().replace(/^#/, "");
    if (hex.length === 3) hex = hex.replace(/./g, "$&$&");
    if (!/^[0-9a-f]{6}$/i.test(hex)) return fallback;
    return [0, 2, 4].map(function (i) { return parseInt(hex.slice(i, i + 2), 16); }).join(",");
  }

  // ------------------------------------------------------- the centrepiece
  window.ContractGlobe = {
    /* Draw a turning earth filling `host`, until `host` leaves the page. */
    mount: function (host) {
      if (!host || !window.requestAnimationFrame) return;
      buildMask();
      var canvas = document.createElement("canvas");
      canvas.setAttribute("aria-hidden", "true");
      canvas.className = "globe-canvas";
      host.appendChild(canvas);
      var s = null, ink = null, last = -1e9, inkAt = -1e9, start = performance.now();
      var DEG_PER_S = 9, FROM = -96;              // North America first, then westward round

      function fit() {
        var r = host.getBoundingClientRect();
        s = surface(canvas, Math.max(1, r.width), Math.max(1, r.height), r.width < 420 ? 9 : 11);
      }
      function colours() {                         // the page's own: they follow the theme
        var css = getComputedStyle(document.documentElement);
        ink = {land: rgbOf(css.getPropertyValue("--text"), "242,242,242"),
               sea: rgbOf(css.getPropertyValue("--muted"), "150,150,150"),
               rim: rgbOf(css.getPropertyValue("--accent"), AMBER),
               us: rgbOf(css.getPropertyValue("--accent"), AMBER)};
      }
      function draw(now) {
        if (!s) return;
        if (now - inkAt > 1000) { colours(); inkAt = now; }
        s.ctx.clearRect(0, 0, s.W, s.H);
        var R = Math.min(s.W, s.H) * 0.46;
        drawGlobe(s, s.W / 2, s.H / 2, R, FROM - (reduce ? 0 : (now - start) / 1000 * DEG_PER_S), 1, ink);
      }
      function tick(now) {
        if (!host.isConnected) return;             // the page moved on: stop
        if (now - last >= 50) { last = now; draw(now); }   // twenty frames a second is plenty
        window.requestAnimationFrame(tick);
      }
      fit();
      // The first frame now, not at the browser's next one: a tab in the
      // background gives no frames, and the globe would stand blank until it did.
      colours();
      inkAt = start;
      draw(start);
      if (window.ResizeObserver) {
        new ResizeObserver(function () { fit(); inkAt = -1e9; draw(performance.now()); }).observe(host);
      }
      if (reduce) return;
      window.requestAnimationFrame(tick);
    }
  };

  // ------------------------------------------------------------ the intro
  var KEY = "foci.intro";
  var match = /[?&]intro(?:=([\d.]+))?(?:&|$)/.exec(location.search);
  var hold = match && match[1] ? parseFloat(match[1]) : null;
  var seen = false;
  try { seen = sessionStorage.getItem(KEY) === "seen"; } catch (e) { /* storage blocked */ }
  if (reduce || (seen && !match) || !window.requestAnimationFrame) return;
  try { sessionStorage.setItem(KEY, "seen"); } catch (e) { /* storage blocked */ }

  var root = document.documentElement;
  root.classList.add("intro-cover");

  var GLOBE_MS = 2000;
  var RIPPLE_MS = 1150;
  var DARK = {land: "242,242,242", sea: "150,150,150", rim: AMBER};
  var canvas, s, cx, cy, R, maxR, start, frame, ended = false;

  function setUp() {
    canvas = document.createElement("canvas");
    canvas.className = "intro-canvas";
    canvas.setAttribute("aria-hidden", "true");
    // Placed here as well as in styles.css, in case the stylesheet is late.
    canvas.style.cssText = "position:fixed;left:0;top:0;width:100vw;height:100vh;z-index:9999";
    if (!measure()) return false;
    document.body.appendChild(canvas);
    return true;
  }

  // The window's size, and everything drawn to it. Again on a resize: a
  // browser sends one as a page settles (a phone, as its address bar does),
  // and ending the intro on it cut it to a quarter of a second.
  function measure() {
    s = surface(canvas, window.innerWidth, window.innerHeight, 13);
    if (!s) return false;
    cx = s.W / 2; cy = s.H * 0.46;
    R = Math.max(70, Math.min(s.W * 0.3, s.H * 0.3, 250));
    maxR = Math.sqrt(Math.max(cx, s.W - cx) * Math.max(cx, s.W - cx)
                     + Math.max(cy, s.H - cy) * Math.max(cy, s.H - cy));
    return true;
  }

  function type(text, row, t0, t1, t, rgb, alpha) {
    var shown = Math.max(0, Math.min(text.length, Math.floor((t - t0) / (t1 - t0) * text.length)));
    if (!shown) return;
    var col = Math.round((cx - text.length * s.cw / 2) / s.cw);
    for (var i = 0; i < shown; i++) if (text[i] !== " ") cell(s, col + i, row, text[i], rgb, alpha);
    if (shown < text.length && Math.floor(t / 120) % 2 === 0) cell(s, col + shown, row, "_", AMBER, alpha);
  }

  // The longitude facing the reader: Greenwich at first, the earth turning
  // west to east until North America faces them as the ripple starts.
  function spinAt(t) {
    return 10 - 110 * (t / GLOBE_MS);
  }

  // Travels out from the globe: a band of characters on black, the page open
  // behind it, and two faint echoes rolling over the page.
  function drawRipple(p, t) {
    var ctx = s.ctx, W = s.W, H = s.H;
    var e = p < 0.5 ? 4 * p * p * p : 1 - Math.pow(-2 * p + 2, 3) / 2;
    var band = Math.max(60, Math.min(W, H) * 0.12);
    var front = R * 0.6 + e * (maxR + band - R * 0.6);
    var open = front - band;
    ctx.clearRect(0, 0, W, H);
    ctx.fillStyle = "#000";
    ctx.fillRect(0, 0, W, H);
    if (open < R * 1.2) drawGlobe(s, cx, cy, R, spinAt(t), Math.max(0, 1 - p * 3), DARK);
    if (open > 0) {
      ctx.save();
      ctx.globalCompositeOperation = "destination-out";
      ctx.fillStyle = "#000";                      // opaque: it is what is taken away
      ctx.beginPath(); ctx.arc(cx, cy, open, 0, Math.PI * 2); ctx.fill();
      ctx.restore();
    }
    var tick = Math.floor(t / 50);
    var rowA = Math.max(0, Math.floor((cy - front) / s.lh));
    var rowB = Math.min(Math.ceil(H / s.lh), Math.ceil((cy + front) / s.lh));
    for (var row = rowA; row <= rowB; row++) {
      var dy = (row + 0.5) * s.lh - cy;
      if (Math.abs(dy) > front) continue;
      var outer = Math.sqrt(front * front - dy * dy);
      var inner = Math.abs(dy) < open ? Math.sqrt(open * open - dy * dy) : 0;
      var spans = [[cx - outer, cx - inner], [cx + inner, cx + outer]];
      for (var k = 0; k < 2; k++) {
        var cA = Math.max(0, Math.floor(spans[k][0] / s.cw));
        var cB = Math.min(Math.ceil(W / s.cw), Math.ceil(spans[k][1] / s.cw));
        for (var col = cA; col <= cB; col++) {
          var dx = (col + 0.5) * s.cw - cx;
          var d = Math.sqrt(dx * dx + dy * dy);
          if (d > front || d < open) continue;
          var f = (d - open) / band;                  // 0 at the trailing edge, 1 at the front
          var jitter = rand(col * 131 + row * 977 + tick) - 0.5;
          var ci = Math.max(0, Math.min(WAVE_RAMP.length - 1,
                                        Math.floor((f + jitter * 0.35) * WAVE_RAMP.length)));
          cell(s, col, row, WAVE_RAMP[ci], f > 0.72 ? AMBER : "242,242,242", 0.2 + 0.8 * f);
        }
      }
    }
    for (var echo = 1; echo <= 2; echo++) {
      var rr = open - echo * band * 0.9;
      if (rr <= 0) continue;
      var alpha = (0.42 - echo * 0.14) * (1 - p * 0.6);
      var steps = Math.ceil(2 * Math.PI * rr / s.cw);
      for (var n = 0; n < steps; n += 2) {
        var a = n / steps * Math.PI * 2;
        var ex = cx + Math.cos(a) * rr, ey = cy + Math.sin(a) * rr;
        if (ex < 0 || ey < 0 || ex > W || ey > H) continue;
        cell(s, Math.floor(ex / s.cw), Math.floor(ey / s.lh), n % 4 ? "~" : "-", AMBER, alpha);
      }
    }
    return p >= 1;                                  // the page is open to its far corners
  }

  function draw(t) {
    if (t < GLOBE_MS) {
      var fade = Math.min(1, t / 250);
      s.ctx.clearRect(0, 0, s.W, s.H);
      s.ctx.fillStyle = "#000";
      s.ctx.fillRect(0, 0, s.W, s.H);
      drawGlobe(s, cx, cy, R, spinAt(t), fade, DARK);
      type("CONTRACT SCREENER", Math.round((cy + R) / s.lh) + 2, 150, 900, t, AMBER, fade);
      return false;
    }
    return drawRipple(Math.min(1, (t - GLOBE_MS) / RIPPLE_MS), t);
  }

  function finish() {
    if (ended) return;
    ended = true;
    cancelAnimationFrame(frame);
    ["keydown", "pointerdown", "wheel", "touchstart"].forEach(function (name) {
      window.removeEventListener(name, finish, true);
    });
    window.removeEventListener("resize", measure);
    root.classList.remove("intro-cover");
    if (!canvas) return;
    canvas.classList.add("done");
    setTimeout(function () { if (canvas.parentNode) canvas.parentNode.removeChild(canvas); }, 220);
  }

  function loop(now) {
    if (ended) return;
    if (start === undefined) start = now;
    if (draw(now - start)) { finish(); return; }
    frame = requestAnimationFrame(loop);
  }

  function begin() {
    try {
      buildMask();
      if (!setUp()) { finish(); return; }
    } catch (e) {
      finish();
      return;
    }
    root.classList.remove("intro-cover");          // the canvas is black from here
    if (hold !== null) {                            // one frame, to look at
      draw(hold * 1000);
      canvas.addEventListener("click", finish);
      return;
    }
    ["keydown", "pointerdown", "wheel", "touchstart"].forEach(function (name) {
      window.addEventListener(name, finish, { capture: true, passive: true });
    });
    window.addEventListener("resize", measure);
    setTimeout(finish, GLOBE_MS + RIPPLE_MS + 1500);  // never stay over the page
    frame = requestAnimationFrame(loop);
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", begin);
  else begin();
})();
