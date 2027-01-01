// 僅在建置時下載固定版本的公開權重。驗證後才交給推論引擎。
import { createHash } from "node:crypto";
import { mkdir, readFile, writeFile } from "node:fs/promises";
import { dirname } from "node:path";
import { setTimeout as sleep } from "node:timers/promises";

const model = "Xenova/opus-mt-en-zh";
const revision = "046f55aec303cdee3e0318604406d4df20f1e8ea";
const files = {
  "config.json": "4727d1229a04f95bf6f39abf949d8080615433d99d6ebd85f81c09edd247d5fa",
  "generation_config.json": "b743baabb7da4c1a2f19fe558bd6b4c0c7c3b0762fcb5ca7a48fe5a2c2219803",
  "onnx/decoder_model_merged_quantized.onnx": "023be4f841f4c47cd65fffcbaa81c0d99d7f7e0138f7ba0e03fa220a4e688aff",
  "onnx/encoder_model_quantized.onnx": "d3b7912bf6a9bd27e4c074c2df91d4ff3d5b4bc5f7f6c8d7cc9c805c98fbafee",
  "tokenizer.json": "d0c7da27056e8f42adce9e76d8e792e5daa64e15f5acd2e7aabf0121877dd4c1",
  "tokenizer_config.json": "a914596e6bff113a8428d4793b586da87cd0b95697a0e72aba90cc1d95858481",
};

async function prepare(file, hash) {
  const path = `.translation/${model}/${file}`;
  const valid = bytes => createHash("sha256").update(bytes).digest("hex") === hash;
  if (await readFile(path).then(valid, () => false)) return;
  await mkdir(dirname(path), { recursive: true });
  for (let attempt = 1; ; attempt++) {
    try {
      const response = await fetch(`https://huggingface.co/${model}/resolve/${revision}/${file}`,
        { signal: AbortSignal.timeout(120000) });
      if (!response.ok) throw new Error(`模型下載失敗 (${response.status})`);
      const bytes = new Uint8Array(await response.arrayBuffer());
      if (!valid(bytes)) throw new Error(`翻譯模型校驗失敗 ${file}`);
      await writeFile(path, bytes);
      return;
    } catch (error) {
      if (attempt === 3) throw error;
      await sleep(2000 * attempt);
    }
  }
}

await Promise.all(Object.entries(files).map(([file, hash]) => prepare(file, hash)));
console.log("已確認新聞翻譯模型完整");
