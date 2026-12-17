const fs = require("fs");
const createDecryptor = require("./decrypt.js");

function payloadFrom(raw) {
  const text = String(raw || "").trim();
  if (!text) {
    return "";
  }
  if (text.startsWith("{")) {
    const parsed = JSON.parse(text);
    if (!parsed || typeof parsed.payload !== "string") {
      throw new Error("missing payload");
    }
    return parsed.payload.trim();
  }
  return text;
}

async function decryptText(decryptor, payload) {
  const alloc = decryptor.cwrap("wasm_alloc", "number", ["number"]);
  const free = decryptor.cwrap("wasm_free", null, ["number"]);
  const decrypt = decryptor.cwrap("wasm_decrypt", "number", ["number", "number"]);
  const getResult = decryptor.cwrap("wasm_get_result", "number", []);
  const getResultLen = decryptor.cwrap("wasm_get_result_len", "number", []);
  const freeResult = decryptor.cwrap("wasm_free_result", null, []);
  const bytes = Uint8Array.from(Buffer.from(payload, "base64"));
  if (!bytes.length) {
    throw new Error("empty payload");
  }
  const ptr = alloc(bytes.length);
  decryptor.HEAPU8.set(bytes, ptr);
  const code = decrypt(ptr, bytes.length);
  free(ptr);
  if (code !== 0) {
    const error = new Error("decrypt failed");
    error.code = code;
    throw error;
  }
  const text = decryptor.UTF8ToString(getResult(), getResultLen());
  freeResult();
  return text;
}

(async () => {
  const raw = fs.readFileSync(0, "utf8");
  const decryptor = await createDecryptor();
  const text = await decryptText(decryptor, payloadFrom(raw));
  process.stdout.write(text);
})().catch((err) => {
  const code = err && err.code;
  if (code) {
    process.stderr.write("decrypt_code=" + code + "\n");
    process.exit(2);
  }
  process.stderr.write(String((err && err.message) || err) + "\n");
  process.exit(1);
});
