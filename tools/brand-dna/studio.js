import {
  deleteBrand, listBrands, loadBrand, rememberBrand, renameBrand, saveBrand,
} from "./profiles.js";
import { fonts, ratio, withImages, validateProfile, download } from "./assets.js";

const $ = (id) => document.getElementById(id);
const roles = ["Фон", "Текст", "Акцент", "Тон", "Деталь"];
const demo = ["#f9ede0", "#3b151e", "#b23436", "#db8665", "#6e764e"];
const label = (f) => (f === "Cormorant" ? "Cormorant Garamond" : f);
for (const id of ["heading", "bodyFont"])
  for (const f of fonts) $(id).add(new Option(label(f), f));
$("bodyFont").value = "Manrope";
const inputs = roles.map((name, i) => {
  const l = document.createElement("label"),
    input = document.createElement("input");
  input.type = "color";
  input.value = demo[i];
  l.append(name, input, document.createElement("span"));
  $("colors").append(l);
  return input;
});
let images = [];
let active = null;
let openedVersion = 0;
let dirty = false;
let busy = false;
const library = $("library");
const question = $("question");
const details = document.querySelector("details");
const header = document.querySelector("header");
const main = document.querySelector("main");
const hex = (rgb) =>
  "#" + rgb.map((n) => Math.round(n).toString(16).padStart(2, "0")).join("");
// Each reference gets equal sample area; ignore invisible background RGB.
function palette(list) {
  const c = document.createElement("canvas");
  c.width = c.height = 96;
  const ctx = c.getContext("2d", { willReadFrequently: true }),
    bins = new Map();
  for (const { img } of list) {
    ctx.clearRect(0, 0, 96, 96);
    ctx.drawImage(img, 0, 0, 96, 96);
    const d = ctx.getImageData(0, 0, 96, 96).data;
    for (let i = 0; i < d.length; i += 4) {
      if (d[i + 3] < 128) continue;
      const key = (d[i] >> 5) * 64 + (d[i + 1] >> 5) * 8 + (d[i + 2] >> 5);
      const bin = bins.get(key) || [0, 0, 0, 0];
      for (let j = 0; j < 3; j++) bin[j] += d[i + j];
      bin[3]++;
      bins.set(key, bin);
    }
  }
  const pool = [...bins.values()]
    .sort((a, b) => b[3] - a[3])
    .map(([r, g, b, n]) => [r / n, g / n, b / n]);
  if (!pool.length) throw Error("В файле нет непрозрачных участков.");
  const chosen = [];
  for (const p of pool) {
    if (chosen.every((q) => Math.hypot(...q.map((v, i) => v - p[i])) > 54))
      chosen.push(p);
    if (chosen.length === 5) break;
  }
  const colors = chosen.map(hex),
    bg = colors.shift();
  const ink = [...colors].sort((a, b) => ratio(bg, b) - ratio(bg, a))[0];
  const text =
    ink && ratio(bg, ink) >= 4.5
      ? ink
      : ratio(bg, "#ffffff") > ratio(bg, "#000000")
        ? "#ffffff"
        : "#000000";
  const rest = colors.filter((x) => x !== text);
  const selected = [bg, text, ...rest];
  while (selected.length < 5) {
    const t = (selected.length - 1) / 5;
    selected.push(
      hex(
        [1, 3, 5].map(
          (i) =>
            parseInt(bg.slice(i, i + 2), 16) * (1 - t) +
            parseInt(text.slice(i, i + 2), 16) * t,
        ),
      ),
    );
  }
  return { selected, count: 1 + Number(text === ink) + rest.length };
}
function replaceSources(next, colors) {
  for (const old of images)
    if (!next.includes(old)) URL.revokeObjectURL(old.img.src);
  images = next;
  inputs.forEach((x, i) => (x.value = colors[i]));
  $("sources").replaceChildren();
  images.forEach((entry, i) => {
    const b = document.createElement("button");
    b.setAttribute("aria-label", `Удалить изображение ${i + 1}`);
    b.append(entry.img, "×");
    b.onclick = () => run(() => updateSources(images.filter((x) => x !== entry)), $("status"));
    $("sources").append(b);
  });
  $("status").textContent = "";
}

function updateSources(next) {
  const result = next.length ? palette(next) : { selected: demo, count: 5 };
  replaceSources(next, result.selected);
  $("status").textContent =
    result.count < 5
      ? `Цветов из фото: ${result.count}. Остальные подобраны для контраста и полноты палитры.`
      : "";
  edited();
}

$("files").onchange = (e) => {
  const files = [...e.target.files];
  e.target.value = "";
  if (!files.length) return;
  if (files.length + images.length > 3) {
    $("status").textContent = "Можно выбрать до трёх изображений. Удалите лишнее.";
    return;
  }
  run(() => withImages(files, [], (added) => updateSources([...images, ...added])), $("status"));
};
function profile() {
  return {
    name: $("brand").value.trim() || "Без названия",
    colors: Object.fromEntries(roles.map((r, i) => [r, inputs[i].value])),
    heading: label($("heading").value),
    body: label($("bodyFont").value),
    rule: $("rule").value.trim(),
    references: images.length,
  };
}
function prompt(p) {
  return `Оформи материал для бренда «${p.name}».\n${Object.entries(p.colors)
    .map(([r, c]) => `${r}: ${c}`)
    .join(
      "\n",
    )}\nЗаголовки: ${p.heading}. Основной текст: ${p.body}.\n${p.rule}\nСохрани исходный логотип и факты. Не выдумывай цены и обещания. Оставь текст редактируемым. Проверь контраст текста (от 4,5:1), обрезку и переносы перед экспортом.`;
}
const ctx = $("card").getContext("2d");
function render() {
  const p = profile(),
    colors = inputs.map((x) => x.value),
    [paper, ink, accent, tone, detail] = colors;
  inputs.forEach((x) => (x.nextSibling.textContent = x.value.toUpperCase()));
  const contrast = ratio(paper, ink);
  $("contrast").textContent =
    `Контраст текста ${contrast.toFixed(2)}:1 · ${contrast < 4.5 ? "увеличьте до 4,5:1" : "проходит AA"}`;
  $("mode").textContent = images.length
    ? `Ваши материалы · ${images.length}/3`
    : active || dirty || !$("brand").value ? p.name : `Пример · ${p.name}`;
  $("prompt").textContent = prompt(p);
  $("message").textContent = "";
  function rect(x, y, w, h, c) {
    ctx.fillStyle = c;
    ctx.fillRect(x, y, w, h);
  }
  function text(t, x, y, size, font = "Manrope", width = 950) {
    ctx.font = `${size}px "${font}"`;
    ctx.fillStyle = ink;
    ctx.fillText(t, x, y, width);
  }
  rect(0, 0, 1080, 1350, paper);
  text("BRAND DNA     /     01", 60, 81, 26);
  text("AllCrew Studio", 824, 81, 26);
  rect(60, 118, 960, 2, ink);
  text(p.name, 55, 287, 161, $("heading").value);
  ctx.save();
  ctx.beginPath();
  ctx.rect(60, 343, 960, 550);
  ctx.clip();
  if (images.length) {
    const w = 960 / images.length;
    images.forEach(({ img }, i) => {
      const s = Math.max(w / img.naturalWidth, 550 / img.naturalHeight),
        sw = w / s,
        sh = 550 / s;
      ctx.drawImage(
        img,
        (img.naturalWidth - sw) / 2,
        (img.naturalHeight - sh) / 2,
        sw,
        sh,
        60 + i * w,
        343,
        w,
        550,
      );
    });
  } else {
    rect(60, 343, 960, 550, accent);
    for (const [x, y, r, c] of [
      [220, 510, 320, tone],
      [840, 820, 380, ink],
      [460, 740, 285, paper],
      [460, 740, 158, detail],
      [460, 740, 62, ink],
    ]) {
      ctx.fillStyle = c;
      ctx.beginPath();
      ctx.arc(x, y, r, 0, Math.PI * 2);
      ctx.fill();
    }
  }
  ctx.restore();
  colors.forEach((c, i) => {
    rect(60 + 192 * i, 948, 192, 110, c);
    text(c.toUpperCase(), 60 + i * 192, 1104, 26);
  });
  rect(60, 948, 960, 1, ink);
  rect(60, 1058, 960, 1, ink);
  rect(60, 948, 1, 110, ink);
  rect(1019, 948, 1, 110, ink);
  text(p.heading, 60, 1240, 52, $("heading").value, 555);
  text(p.body, 660, 1240, 38, $("bodyFont").value, 355);
  text("Заголовки", 60, 1297, 24);
  text("Основной текст", 660, 1297, 24);
}
$("png").onclick = () =>
  $("card").toBlob((b) => download(b, "Brand-Snapshot.png"));
$("pdf").onclick = () => window.print();
$("copy").onclick = async () => {
  try {
    await navigator.clipboard.writeText(prompt(profile()));
    $("message").textContent = "Инструкция скопирована.";
  } catch {
    $("message").textContent =
      "Выделите текст инструкции и скопируйте его вручную.";
  }
};
const tasks = {
  carousel:
    "Подготовь карусель из 6 слайдов 1080×1350. Обложка, четыре тезиса, заключение.",
  presentation:
    "Собери презентацию 16:9. На каждом слайде один вывод и одно подтверждение.",
  website:
    "Собери адаптивную страницу для 390 и 1440 px. Вынеси цвета в CSS-переменные.",
  photography:
    "Предложи три предметных кадра: общий план, деталь, применение. Сохрани форму и надписи на упаковке.",
  illustration:
    "Собери плоскую иллюстрацию из отдельных редактируемых векторных объектов, без текста.",
};
$("zip").onclick = async () => {
  const p = profile(),
    z = new JSZip(),
    rules = prompt(p);
  z.file("brand.json", JSON.stringify(p, null, 2));
  z.file("BRAND.md", rules);
  z.file(
    "SKILL.md",
    `---\nname: brand-dna\ndescription: Apply the approved brand profile to visual materials.\n---\n\n${rules}\n\nВыбери задачу в prompts/ и запроси исходный материал, если его нет.`,
  );
  for (const [k, t] of Object.entries(tasks))
    z.file(
      `prompts/${k}.md`,
      `${rules}\n\n${t}\n\nМатериал: [вставьте текст или приложите файл]`,
    );
  download(
    await z.generateAsync({ type: "blob", compression: "DEFLATE" }),
    "Brand-AI-Kit.zip",
  );
};
function showState() {
  $("saveState").textContent = dirty
    ? openedVersion && openedVersion !== active.version
      ? `Версия ${openedVersion} · черновик`
      : "Не сохранено"
    : active ? `Сохранено · версия ${active.version}` : "Черновик";
}

function edited() {
  dirty = true;
  showState();
  render();
}

document.querySelector(".editor").addEventListener("input", (event) => {
  if (event.target !== $("files")) edited();
});

function storageMessage(error) {
  if (error?.name === "QuotaExceededError")
    return "Не хватает места. Освободите память устройства и сохраните ещё раз.";
  if (error?.constructor === Error) return error.message;
  return "Не удалось обратиться к локальному хранилищу. Проверьте разрешения и свободное место. Экспорт доступен.";
}

// Serialize changes while an image is decoding or a transaction is in flight.
async function run(action, output = $("storageError")) {
  if (busy) return;
  busy = true;
  output.textContent = "";
  header.inert = main.inert = library.inert = question.inert = true;
  $("saveState").textContent = "Подождите…";
  try {
    await action();
  } catch (error) {
    output.textContent = storageMessage(error);
    output.scrollIntoView({ block: "nearest" });
  } finally {
    header.inert = main.inert = library.inert = question.inert = false;
    busy = false;
    showState();
    syncBack();
  }
}

function setEditor(brand, version, data, sources) {
  active = brand;
  openedVersion = version;
  dirty = !!brand && version !== brand.version;
  $("brand").value = data.name;
  $("heading").value = data.heading;
  $("bodyFont").value = data.body;
  $("rule").value = data.rule;
  replaceSources(sources, data.colors);
  details.open = false;
  $("storageError").textContent = "";
  render();
}

async function restore(brand, version) {
  const saved = await loadBrand(brand, version);
  if (!saved) return;
  const { data, files } = saved;
  validateProfile(data);
  await withImages(files, data.keys, async (sources) => {
    if (brand) await rememberBrand(brand);
    setEditor(saved.brand, saved.version, data, sources);
  });
}

function save(openCarousel = false) {
  const name = $("brand").value.trim();
  if (!name) {
    $("storageError").textContent = "Укажите название бренда.";
    $("brand").focus();
    $("storageError").scrollIntoView({ block: "nearest" });
    return;
  }
  run(async () => {
    if (!openCarousel || !active || dirty) {
      const { head, keys } = await saveBrand(active, {
        name, colors: inputs.map((input) => input.value),
        heading: $("heading").value, body: $("bodyFont").value, rule: $("rule").value,
      }, images);
      images.forEach((image, i) => (image.key = keys[i]));
      active = head;
      openedVersion = head.version;
      $("brand").value = name;
      dirty = false;
      render();
    } else {
      await rememberBrand(active);
    }
    if (openCarousel) location.assign(`../carousel/#brand=${encodeURIComponent(active.id)}`);
  });
}
$("save").onclick = () => save();
$("carousel").onclick = () => save(true);

function ask(title, text, button, accept, name) {
  $("questionTitle").textContent = title;
  $("explanation").textContent = text;
  $("nameField").hidden = $("newName").disabled = name === undefined;
  $("newName").value = name ?? "";
  $("confirm").textContent = button;
  $("questionError").textContent = "";
  $("answer").onsubmit = (event) => {
    event.preventDefault();
    run(async () => {
      await accept($("newName").value.trim());
      question.close();
    }, $("questionError"));
  };
  question.showModal();
  if (name !== undefined) $("newName").select();
  syncBack();
}

function switchEditor(action) {
  const change = async () => {
    await action();
    library.close();
    window.scrollTo(0, 0);
  };
  if (dirty) {
    ask("Продолжить без сохранения?", "Изменения в черновике будут потеряны. Сохранённые версии останутся в «Моих брендах».", "Не сохранять", change);
  } else {
    run(change, library.open ? $("libraryError") : $("storageError"));
  }
}

function startDraft(example = false) {
  setEditor(null, 0, {
    name: example ? $("brand").defaultValue : "",
    colors: demo, heading: "Cormorant", body: "Manrope",
    rule: example ? $("rule").defaultValue : "",
  }, []);
}

$("newBrand").onclick = () => switchEditor(() => startDraft());
$("reset").onclick = () => switchEditor(() => startDraft(true));
$("cancel").onclick = () => question.close();
$("closeLibrary").onclick = () => library.close();

function actionButton(text, handler) {
  const button = document.createElement("button");
  button.textContent = text;
  button.onclick = handler;
  return button;
}

function brandRow(brand) {
  const row = document.createElement("article");
  const title = document.createElement("b");
  title.textContent = brand.name;
  const date = document.createElement("small");
  date.textContent = new Date(brand.updated).toLocaleString("ru", {
    dateStyle: "short", timeStyle: "short",
  });
  const versions = document.createElement("select");
  versions.setAttribute("aria-label", `Версия: ${brand.name}`);
  for (let i = brand.version; i > 0; i--)
    versions.add(new Option(`Версия ${i}`, i));
  const open = actionButton("Продолжить", () =>
    switchEditor(() => restore(brand, Number(versions.value))));
  const rename = actionButton("Переименовать", () => {
    ask("Переименовать бренд", "Создадим версию с новым именем на основе последнего сохранения.", "Переименовать", async (name) => {
      if (name === brand.name) return;
      const head = await renameBrand(brand, name);
      if (active?.id === brand.id && active.version === brand.version) {
        if (openedVersion === active.version) {
          if ($("brand").value.trim() === active.name) $("brand").value = name;
          openedVersion = head.version;
        }
        active = head;
        render();
      }
      row.replaceWith(brandRow(head));
    }, brand.name);
  });
  const remove = actionButton("Удалить", () => {
    const current = active?.id === brand.id;
    const warning = current && dirty ? " Несохранённые изменения тоже исчезнут." : "";
    ask("Удалить бренд?", `Все версии, фото и черновик карусели «${brand.name}» будут удалены без возможности восстановления.${warning}`, "Удалить", async () => {
      await deleteBrand(brand);
      if (current) startDraft(true);
      row.remove();
      if (!$("brandList").childElementCount) library.close();
    });
  });
  remove.className = "danger";
  const controls = document.createElement("div");
  controls.className = "brandControls";
  controls.append(versions, open, rename, remove);
  row.append(title, date, controls);
  return row;
}

$("libraryButton").onclick = async () => {
  library.showModal();
  $("brandList").replaceChildren();
  syncBack();
  await run(async () => {
    const brands = await listBrands();
    $("brandList").replaceChildren(...brands.map(brandRow));
    if (!brands.length)
      $("brandList").textContent = "Здесь пока пусто. Заполните профиль и нажмите «Сохранить».";
  }, $("libraryError"));
};

$("preview").onclick = () => $("result").scrollIntoView();
let back;
function syncBack() {
  if (!back) return;
  if (question.open || library.open || details.open) back.show();
  else back.hide();
}
for (const dialog of [question, library]) {
  dialog.onclose = syncBack;
  dialog.oncancel = (event) => {
    if (busy) event.preventDefault();
  };
}
details.ontoggle = syncBack;
window.studioTelegram.then((button) => {
  back = button;
  syncBack();
  back?.onClick(() => {
    if (busy) return;
    if (question.open) question.close();
    else if (library.open) library.close();
    else details.open = false;
  });
});

render();
run(() => restore());
Promise.all(
  ["Manrope", "Cormorant"].map((name) => document.fonts.load(`32px ${name}`)),
).then(render);
