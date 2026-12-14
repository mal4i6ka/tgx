import { ratio } from "../brand-dna/assets.js";

const graphemes = new Intl.Segmenter(undefined, { granularity: "grapheme" });
const number = (n) => String(n).padStart(2, "0");

function wrap(ctx, text, width, limit) {
  const lines = [];
  let line = "";
  const push = () => {
    lines.push(line);
    line = "";
    return lines.length < limit;
  };
  for (const token of text.matchAll(/[^\S\n]*(?:\n|\S+)/gu)) {
    const word = token[0];
    if (word.endsWith("\n")) {
      if (!push()) return null;
      continue;
    }
    if (line && ctx.measureText(line + word).width <= width) {
      line += word;
      continue;
    }
    if (line && !push()) return null;
    line = word.trimStart();
    if (ctx.measureText(line).width <= width) continue;
    // A URL or a word wider than the measure can break only between graphemes.
    const segments = graphemes.segment(line);
    line = "";
    for (const { segment } of segments) {
      if (ctx.measureText(line + segment).width > width && (!line || !push())) return null;
      line += segment;
    }
  }
  lines.push(line);
  return lines;
}

// Measure with the same loaded fonts and canvas geometry used for PNG output.
export function layout(ctx, profile, text, index, count) {
  text = text.trim();
  if (!text) return null;
  const cover = index === 0, closing = index === count - 1;
  const family = cover || closing ? profile.heading : profile.body;
  const width = closing ? 896 : 936;
  const height = cover ? 536 : closing ? 588 : 742;
  const min = cover ? 54 : closing ? 50 : 44;
  const max = cover ? 170 : closing ? 132 : 88;
  const leading = cover ? 1.08 : closing ? 1.12 : 1.24;
  let result = null;
  let low = min, high = max;
  while (low <= high) {
    const size = Math.floor((low + high) / 2);
    const step = Math.ceil(size * leading);
    const font = `${size}px "${family}"`;
    ctx.font = font;
    const lines = wrap(ctx, text, width, Math.floor(height / step));
    if (lines && lines.every((line) => {
      const m = ctx.measureText(line);
      return m.width <= width && m.actualBoundingBoxLeft <= 24 &&
        m.actualBoundingBoxRight <= width + 24 &&
        m.actualBoundingBoxAscent <= size + 14 && m.actualBoundingBoxDescent <= size * 0.4;
    })) {
      result = { lines, font, step, size };
      low = size + 1;
    } else high = size - 1;
  }
  return result;
}

function readable(bg, preferred) {
  if (ratio(bg, preferred) >= 4.5) return preferred;
  return ratio(bg, "#ffffff") > ratio(bg, "#000000") ? "#ffffff" : "#000000";
}

export function draw(ctx, profile, image, block, index, count) {
  const [paper, ink, accent, tone, detail] = profile.colors;
  const cover = index === 0, closing = index === count - 1;
  const bg = closing ? accent : paper;
  const color = readable(bg, closing ? paper : ink);
  const rect = (x, y, w, h, fill) => {
    ctx.fillStyle = fill;
    ctx.fillRect(x, y, w, h);
  };
  function circle(x, y, radius, fill) {
    ctx.beginPath();
    ctx.arc(x, y, radius, 0, Math.PI * 2);
    ctx.fillStyle = fill;
    ctx.fill();
  }
  function art(x, y, w, h, round = false) {
    ctx.save();
    ctx.beginPath();
    if (round) ctx.arc(x + w / 2, y + h / 2, w / 2, 0, 2 * Math.PI);
    else ctx.rect(x, y, w, h);
    ctx.clip();
    if (image) {
      const scale = Math.max(w / image.naturalWidth, h / image.naturalHeight);
      const sw = w / scale, sh = h / scale;
      ctx.drawImage(image, (image.naturalWidth - sw) / 2, (image.naturalHeight - sh) / 2, sw, sh, x, y, w, h);
    } else {
      rect(x, y, w, h, tone);
      circle(x + w * 0.28, y + h * 0.8, h * 0.78, detail);
      circle(x + w * 0.78, y + h * 0.18, h * 0.62, ink);
      circle(x + w * 0.54, y + h * 0.52, h * 0.4, paper);
      circle(x + w * 0.54, y + h * 0.52, h * 0.22, accent);
    }
    ctx.restore();
  }
  ctx.save();
  rect(0, 0, 1080, 1350, bg);
  ctx.fillStyle = color;
  ctx.font = `32px "${profile.body}"`;
  ctx.fillText(profile.name, 66, 84, 750);
  ctx.textAlign = "right";
  ctx.fillText(`${number(index + 1)} / ${number(count)}`, 1014, 84);
  ctx.textAlign = "left";
  rect(66, 118, 948, 2, color);
  let center;
  if (cover) {
    art(0, 746, 1080, 604);
    rect(66, 733, 215, 26, accent);
    center = 418;
  } else if (closing) {
    art(350, 168, 380, 380, true);
    rect(466, 1254, 148, 10, color);
    center = 891;
  } else {
    art(472, 162, 542, 274);
    ctx.font = `278px "${profile.heading}"`;
    ctx.fillStyle = ratio(paper, accent) >= 3 ? accent : color;
    ctx.fillText(number(index + 1), 56, 399, 388);
    rect(66, 1278, 948, 6, tone);
    rect(66, 1278, 948 * (index + 1) / count, 6, accent);
    center = 852;
  }
  ctx.fillStyle = color;
  if (block) {
    const { lines, step, font, size } = block;
    ctx.font = font;
    if (closing) ctx.textAlign = "center";
    const first = center - (lines.length - 1) * step / 2 + size * 0.33;
    lines.forEach((line, i) => ctx.fillText(line, closing ? 540 : 72, first + i * step));
  } else {
    ctx.font = '42px Manrope';
    ctx.textAlign = "center";
    ctx.fillText("Проверьте текст слайда", 540, center);
  }
  ctx.restore();
}
