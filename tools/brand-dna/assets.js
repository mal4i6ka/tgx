export const fonts = ["Cormorant", "Manrope", "Georgia", "Arial"];

export function validateProfile(data) {
  if (typeof data.name !== "string" || !data.name.trim() || data.name.length > 55 ||
      typeof data.rule !== "string" || data.rule.length > 500 ||
      !fonts.includes(data.heading) || !fonts.includes(data.body) ||
      !Array.isArray(data.colors) || data.colors.length !== 5 ||
      !data.colors.every((color) => /^#[0-9a-f]{6}$/i.test(color)))
    throw Error("Не удалось прочитать настройки этой версии.");
}

function luminance(color) {
  return [0.2126, 0.7152, 0.0722].reduce((sum, weight, i) => {
    const v = parseInt(color.slice(i * 2 + 1, i * 2 + 3), 16) / 255;
    return sum + weight * (v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4);
  }, 0);
}

export function ratio(a, b) {
  const x = luminance(a) + 0.05, y = luminance(b) + 0.05;
  return Math.max(x / y, y / x);
}

export async function withImages(files, keys, apply) {
  const additions = [];
  try {
    for (const [i, file] of files.entries()) {
      if (!(file instanceof Blob) ||
          !["image/png", "image/jpeg", "image/webp"].includes(file.type) ||
          file.size > 12 * 1024 * 1024)
        throw Error("Нужен JPG, PNG или WebP до 12 МБ.");
      const img = new Image();
      img.alt = "";
      img.src = URL.createObjectURL(file);
      additions.push({ img, file, key: keys[i] });
      await img.decode();
    }
    await apply(additions);
  } catch (error) {
    for (const entry of additions) URL.revokeObjectURL(entry.img.src);
    if (error.name === "EncodingError") throw Error("Не удалось прочитать изображение.");
    throw error;
  }
}

export function download(blob, name) {
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = name;
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 30000);
}
