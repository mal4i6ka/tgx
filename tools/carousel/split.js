// Keep the exact separators outside the editable slide text. Reflow never has
// to guess which newlines or spaces were part of the original manuscript.
export function manuscript(slides) {
  return slides.map(({ text, after }) => text + after).join("");
}

export function splitText(source, requested, fits) {
  const breaks = [];
  let paragraphs = 1, sentences = 1;
  for (const match of source.matchAll(/\S+(\s*)/gu)) {
    const after = match[1];
    const end = match.index + match[0].length;
    if (end === source.length) break;
    const paragraph = after.includes("\n");
    const sentence = paragraph || /[.!?…][»”"')]*$/u.test(match[0].trimEnd());
    if (paragraph) paragraphs++;
    if (sentence) sentences++;
    breaks.push({ end, after, penalty: paragraph ? 0 : sentence ? 0.28 : 0.65 });
  }
  const max = Math.min(8, breaks.length + 1);
  if (max < (requested || 3))
    throw Error(`Недостаточно текста. Минимальное число слов: ${requested || 3}.`);

  const preferred = paragraphs >= 3 ? paragraphs : sentences;
  const estimate = Math.max(3, Math.ceil(source.length / 180), Math.min(8, preferred));
  let count = requested || Math.min(max, estimate);
  for (;;) {
    const slides = [];
    let start = 0, first = 0;
    // When the author already supplied one idea per slide, respect those
    // boundaries unless a page would overflow.
    if (paragraphs === count || sentences === count) {
      const threshold = paragraphs === count ? 0 : 0.28;
      for (const { end, after, penalty } of breaks) {
        if (penalty > threshold) continue;
        slides.push({ text: source.slice(start, end - after.length), after });
        start = end;
      }
      slides.push({ text: source.slice(start), after: "" });
      if (slides.every((slide, i) => fits(slide.text, i, count))) return slides;
      slides.length = 0;
      start = 0;
    }
    for (let remaining = count; remaining > 1; remaining--) {
      // Favour a short cover and closing line, but never strand an empty slide.
      const average = (source.length - start) / remaining;
      const target = start + average * (start === 0 ? 0.72 : remaining === 2 ? 1.18 : 1);
      let best = first, score = Infinity;
      for (let j = first; j <= breaks.length - remaining + 1; j++) {
        const { end, penalty } = breaks[j];
        const distance = Math.abs(end - target) / average;
        if (end > target && distance > score) break;
        if (distance + penalty < score) {
          best = j;
          score = distance + penalty;
        }
      }
      const { end, after } = breaks[best];
      slides.push({ text: source.slice(start, end - after.length), after });
      start = end;
      first = best + 1;
    }
    slides.push({ text: source.slice(start), after: "" });
    if (requested || count === max || slides.every((slide, i) => fits(slide.text, i, count)))
      return slides;
    count++;
  }
}
