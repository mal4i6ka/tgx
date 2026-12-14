// Keep the library lightweight. Revisions share immutable originals within one brand.
const schema = 1;
const stores = ["brands", "versions", "images", "settings"];

function openDatabase() {
  return new Promise((resolve, reject) => {
    const request = indexedDB.open("allcrew-studio-brand-dna", schema);
    let blocked = false;
    request.onblocked = () => {
      blocked = true;
      reject(new Error("Закройте другие вкладки Brand DNA и повторите попытку."));
    };
    request.onupgradeneeded = () => {
      for (const name of stores) request.result.createObjectStore(name);
    };
    request.onerror = () => reject(request.error);
    request.onsuccess = () => {
      if (blocked) request.result.close();
      else resolve(request.result);
    };
  });
}

function read(request) {
  return new Promise((resolve, reject) => {
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}

async function transaction(names, mode, run) {
  const db = await openDatabase();
  try {
    const tx = db.transaction(names, mode);
    const done = new Promise((resolve, reject) => {
      tx.oncomplete = resolve;
      tx.onabort = () => reject(tx.error);
    });
    const tables = Object.fromEntries(names.map((name) => [name, tx.objectStore(name)]));
    let result;
    try {
      // Only await requests from this transaction, never image decoding or UI.
      result = await run(tables);
    } catch (error) {
      try {
        tx.abort();
      } catch (abortError) {
        if (abortError.name !== "InvalidStateError") throw abortError;
      }
      await done.catch(() => {});
      throw error;
    }
    await done;
    return result;
  } finally {
    db.close();
  }
}

async function checkHead(brands, expected) {
  const head = await read(brands.get(expected.id));
  if (!head || head.version !== expected.version)
    throw new Error("Бренд изменён или удалён в другой вкладке. Откройте «Мои бренды» заново.");
  if (head.schema !== schema) throw new Error("Эта версия профиля не поддерживается.");
}

export function listBrands() {
  return transaction(["brands"], "readonly", async ({ brands }) => {
    const list = await read(brands.getAll());
    return list.sort((a, b) => b.updated - a.updated);
  });
}

export function loadBrand(brand, version) {
  return transaction(stores, "readonly", async ({ brands, versions, images, settings }) => {
    if (!brand) {
      const last = await read(settings.get("last"));
      if (!last) return null;
      brand = await read(brands.get(last));
      if (!brand) return null;
      version = brand.version;
    }
    const data = await read(versions.get([brand.id, version]));
    if (brand.schema !== schema || data?.schema !== schema ||
        !Array.isArray(data.keys) || data.keys.length > 3)
      throw new Error("Версия профиля повреждена или не поддерживается.");
    const files = await Promise.all(data.keys.map((key) => read(images.get([brand.id, key]))));
    return { brand, version, data, files };
  });
}

export function loadCarousel(brand) {
  return transaction(["brands", "settings"], "readonly", async ({ brands, settings }) => {
    await checkHead(brands, brand);
    return read(settings.get(["carousel", brand.id]));
  });
}

export function saveCarousel(brand, draft) {
  return transaction(["brands", "settings"], "readwrite", async ({ brands, settings }) => {
    await checkHead(brands, brand);
    settings.put(draft, ["carousel", brand.id]);
  });
}

export function rememberBrand(brand) {
  return transaction(["brands", "settings"], "readwrite", async ({ brands, settings }) => {
    await checkHead(brands, brand);
    settings.put(brand.id, "last");
  });
}

function appendVersion({ brands, versions }, id, version, data) {
  const head = { id, version, schema, name: data.name, updated: Date.now() };
  versions.add(data, [id, version]);
  brands.put(head, id);
  return head;
}

export function saveBrand(brand, fields, sources) {
  return transaction(stores, "readwrite", async (tables) => {
    if (brand) await checkHead(tables.brands, brand);
    const id = brand?.id ?? crypto.randomUUID();
    const version = (brand?.version ?? 0) + 1;
    const keys = sources.map(({ key, file }, index) => {
      if (key) return key;
      const nextKey = `${version}:${index}`;
      tables.images.add(file.slice(0, file.size, file.type), [id, nextKey]);
      return nextKey;
    });
    const head = appendVersion(tables, id, version, { ...fields, schema, keys });
    tables.settings.put(id, "last");
    return { head, keys };
  });
}

export function renameBrand(brand, name) {
  return transaction(["brands", "versions"], "readwrite", async (tables) => {
    await checkHead(tables.brands, brand);
    const data = await read(tables.versions.get([brand.id, brand.version]));
    if (data?.schema !== schema) throw new Error("Не удалось прочитать профиль.");
    return appendVersion(tables, brand.id, brand.version + 1, { ...data, name });
  });
}

export function deleteBrand(brand) {
  return transaction(stores, "readwrite", async ({ brands, versions, images, settings }) => {
    await checkHead(brands, brand);
    const range = IDBKeyRange.bound([brand.id], [brand.id, []]);
    versions.delete(range);
    images.delete(range);
    brands.delete(brand.id);
    settings.delete(["carousel", brand.id]);
    if (await read(settings.get("last")) === brand.id) settings.delete("last");
  });
}
