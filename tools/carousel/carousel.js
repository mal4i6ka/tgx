import { listBrands, loadBrand, loadCarousel, saveCarousel, rememberBrand } from "../brand-dna/profiles.js";
import { validateProfile, withImages, download } from "../brand-dna/assets.js";
import { splitText, manuscript } from "./split.js";
import { layout, draw } from "./layout.js";

const $ = (id) => document.getElementById(id);
const ctx = $("slide").getContext("2d");
let brands, current, profile, draft;
let photos = [], blocks = [];
let saving = Promise.resolve(true);
let busy = false;

function storageError(error) {
  $("storageError").textContent = error?.constructor === Error ? error.message :
    "Не удалось прочитать или сохранить данные. Проверьте разрешения браузера и свободное место.";
}

function persist() {
  $("saveState").textContent = "Сохраняем…";
  // Coalesce typing while a transaction is in flight. Switches await the last write.
  const pending = saving.then(async () => {
    if (pending !== saving) return true;
    try {
      await saveCarousel(current, draft);
      if (pending === saving) {
        $("saveState").textContent = "Черновик сохранён";
        $("storageError").textContent = "";
      }
      return true;
    } catch (error) {
      $("saveState").textContent = "Не сохранено";
      storageError(error);
      return false;
    }
  });
  saving = pending;
  return pending;
}

function measure(text, index, count) {
  return layout(ctx, profile, text, index, count);
}

function problems() {
  const empty = [], overflow = [];
  blocks.forEach((block, i) => {
    if (!block) (draft.slides[i].text.trim() ? overflow : empty).push(i + 1);
    $("pages").children[i].classList.toggle("danger", !block);
  });
  $("problem").textContent = [
    empty.length ? `Нет текста: ${empty.join(", ")}.` : "",
    overflow.length ? `Текст не помещается: ${overflow.join(", ")}. Сократите его или разбейте заново через «Весь текст».` : "",
  ].filter(Boolean).join(" ");
  $("export").disabled = !!(empty.length || overflow.length);
  return $("export").disabled;
}

function preview() {
  const { slides, index } = draft;
  const slide = slides[index];
  const photo = slide ? slide.photo : photos[0]?.key;
  const image = photos.find(({ key }) => key === photo)?.img;
  const block = slide ? blocks[index] : measure(profile.name, 0, 3);
  draw(ctx, profile, image, block, index, slides.length || 3);
  $("title").textContent = draft.source !== null ? (slide ? "До переразбиения" : "Пример обложки") :
    `Слайд ${index + 1} из ${slides.length}`;
  $("slide").setAttribute("aria-label", slide?.text || profile.name);
  for (const button of $("photos").children)
    button.setAttribute("aria-pressed", String(button.value === (photo ?? "")));
}

function showSlide(index) {
  const { slides } = draft;
  draft.index = index;
  $("copy").value = slides[index].text;
  $("kind").textContent = index === 0 ? "Обложка" : index === slides.length - 1 ? "Финал" : `Слайд ${index + 1}`;
  $("prev").disabled = index === 0;
  $("next").disabled = index === slides.length - 1;
  Array.from($("pages").children).forEach((button, i) => {
    button.setAttribute("aria-current", i === index ? "page" : "false");
  });
  preview();
}

function refresh() {
  const { slides, source, index } = draft;
  const composing = source !== null;
  $("compose").hidden = !composing;
  $("edit").hidden = $("pager").hidden = composing;
  $("message").textContent = $("inputError").textContent = "";
  if (composing) {
    $("source").value = source;
    $("count").value = draft.count;
    $("generate").textContent = slides.length ? "Разбить заново" : "Создать карусель";
    $("cancel").hidden = !slides.length;
    preview();
    return;
  }
  $("pages").replaceChildren(...slides.map((_, i) => {
    const button = document.createElement("button");
    button.textContent = i + 1;
    button.setAttribute("aria-label", `Слайд ${i + 1}`);
    button.onclick = () => go(i);
    return button;
  }));
  $("format").textContent = `${slides.length} PNG · 1080 × 1350 · по порядку`;
  problems();
  showSlide(index);
}

function photoButton(entry, i) {
  const button = document.createElement("button");
  button.value = entry?.key ?? "";
  if (entry) {
    button.setAttribute("aria-label", `Фото ${i + 1}`);
    button.append(entry.img);
  } else button.textContent = "Без фото";
  button.onclick = () => {
    draft.slides[draft.index].photo = entry?.key ?? null;
    preview();
    persist();
  };
  return button;
}

async function openBrand(brand) {
  busy = true;
  document.querySelector("main").inert = true;
  try {
    if (!await saving && !await persist()) return;
    const [{ data, files }, saved] = await Promise.all([
      loadBrand(brand, brand.version), loadCarousel(brand),
    ]);
    validateProfile(data);
    const next = saved ?? { source: "", count: 0, slides: [], index: 0 };
    await withImages(files, data.keys, async (images) => {
      await Promise.all([data.heading, data.body, "Manrope"].map((f) => document.fonts.load(`48px "${f}"`)));
      await rememberBrand(brand);
      for (const old of photos) URL.revokeObjectURL(old.img.src);
      current = brand;
      profile = data;
      photos = images;
      draft = next;
    });
    for (const slide of draft.slides)
      if (slide.photo && !data.keys.includes(slide.photo)) slide.photo = null;
    blocks = draft.slides.map((s, i) => measure(s.text, i, draft.slides.length));
    $("palette").replaceChildren(...data.colors.map((color) => {
      const swatch = document.createElement("span");
      swatch.style.background = color;
      swatch.title = color;
      return swatch;
    }));
    $("fonts").textContent = `${data.heading} / ${data.body}`;
    $("photos").replaceChildren(photoButton(), ...photos.map(photoButton));
    $("photos").hidden = !photos.length;
    $("noPhotos").hidden = !!photos.length;
    $("storageError").textContent = "";
    $("saveState").textContent = saved ? "Черновик восстановлен" : "";
    $("controls").hidden = $("previewArea").hidden = false;
    const params = new URLSearchParams(location.hash.slice(1));
    params.set("brand", brand.id);
    history.replaceState(null, "", `#${params}`);
    refresh();
  } catch (error) {
    storageError(error);
  } finally {
    $("brand").value = current?.id ?? "";
    document.querySelector("main").inert = false;
    busy = false;
  }
}

$("brand").onchange = () => openBrand(brands.find((b) => b.id === $("brand").value));
$("source").oninput = () => {
  draft.source = $("source").value;
  $("inputError").textContent = "";
  persist();
};
$("count").onchange = () => {
  draft.count = Number($("count").value);
  persist();
};
$("generate").onclick = () => {
  let slides;
  try {
    slides = splitText(draft.source, draft.count, measure);
  } catch (error) {
    $("inputError").textContent = error.message;
    return;
  }
  slides.forEach((slide, i) => {
    if (draft.slides[i]) slide.photo = draft.slides[i].photo;
    else slide.photo = photos.length ? photos[i % photos.length].key : null;
  });
  draft.slides = slides;
  draft.source = null;
  draft.index = 0;
  blocks = slides.map((s, i) => measure(s.text, i, slides.length));
  refresh();
  persist();
  window.scrollTo(0, 0);
};
$("rewrite").onclick = () => {
  draft.source = manuscript(draft.slides);
  refresh();
  persist();
  $("source").focus();
};
$("cancel").onclick = () => {
  draft.source = null;
  refresh();
  persist();
};
$("copy").oninput = () => {
  const { index, slides } = draft;
  slides[index].text = $("copy").value;
  blocks[index] = measure(slides[index].text, index, slides.length);
  problems();
  preview();
  persist();
};

function go(index) {
  if (busy || draft.source !== null || index < 0 || index >= draft.slides.length) return;
  showSlide(index);
  persist();
}
$("prev").onclick = () => go(draft.index - 1);
$("next").onclick = () => go(draft.index + 1);
$("pager").onkeydown = (event) => {
  if (!["ArrowLeft", "ArrowRight"].includes(event.key)) return;
  event.preventDefault();
  go(draft.index + (event.key === "ArrowLeft" ? -1 : 1));
  $("pages").children[draft.index].focus();
};
let startX;
$("slide").onpointerdown = (event) => {
  startX = event.clientX;
  $("slide").setPointerCapture(event.pointerId);
};
$("slide").onpointerup = (event) => {
  const dx = event.clientX - startX;
  if (Math.abs(dx) > 45) go(draft.index + (dx < 0 ? 1 : -1));
};

$("export").onclick = async () => {
  const { slides } = draft;
  blocks = slides.map((s, i) => measure(s.text, i, slides.length));
  if (problems()) return;
  busy = true;
  document.querySelector("main").inert = true;
  $("message").textContent = "";
  try {
    const zip = new JSZip();
    const output = document.createElement("canvas");
    output.width = 1080;
    output.height = 1350;
    const target = output.getContext("2d");
    for (const [i, slide] of slides.entries()) {
      $("export").textContent = `Готовим PNG ${i + 1} из ${slides.length}…`;
      const image = photos.find(({ key }) => key === slide.photo)?.img;
      draw(target, profile, image, blocks[i], i, slides.length);
      const png = await new Promise((resolve) => output.toBlob(resolve, "image/png"));
      if (!png) throw Error("PNG");
      zip.file(`${String(i + 1).padStart(2, "0")}.png`, png);
    }
    download(await zip.generateAsync({ type: "blob" }), "Carousel.zip");
  } catch {
    $("message").textContent = "Не удалось собрать ZIP. Проверьте свободную память и повторите попытку.";
  } finally {
    $("export").textContent = "Скачать ZIP";
    document.querySelector("main").inert = false;
    busy = false;
  }
};

$("toBrand").onclick = async (event) => {
  event.preventDefault();
  if (!busy && (await saving || await persist())) location.assign($("toBrand").href);
};
window.studioTelegram.then((back) => {
  back?.onClick(() => $("toBrand").click());
  back?.show();
});

async function start() {
  brands = await listBrands();
  if (!brands.length) {
    $("empty").hidden = false;
    return;
  }
  for (const brand of brands) $("brand").add(new Option(brand.name, brand.id));
  $("picker").hidden = false;
  const id = new URLSearchParams(location.hash.slice(1)).get("brand");
  const selected = id ? brands.find((b) => b.id === id) : brands[0];
  if (selected) await openBrand(selected);
  else {
    $("brand").selectedIndex = -1;
    $("storageError").textContent = "Бренд не найден. Выберите другой профиль.";
  }
}
start().catch(storageError);
