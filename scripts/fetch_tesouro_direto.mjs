import fs from "node:fs";
import puppeteer from "puppeteer-core";

const PAGE = "https://www.tesourodireto.com.br/o/c/rentabilidades/";
const DATA = "https://www.tesourodireto.com.br/o/c/rentabilidades/?pageSize=100";
const UA =
  "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36";

function chromePath() {
  if (process.env.CHROME_BIN) return process.env.CHROME_BIN;
  const candidates = [
    "/usr/bin/google-chrome-stable",
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
  ];
  return candidates.find((path) => fs.existsSync(path));
}

async function once(executablePath) {
  const browser = await puppeteer.launch({
    executablePath,
    headless: true,
    args: ["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
  });
  try {
    const page = await browser.newPage();
    await page.setUserAgent(UA);
    await page.setExtraHTTPHeaders({ "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8" });
    await page.goto(PAGE, {
      waitUntil: "domcontentloaded",
      timeout: 35000,
      referer: "https://www.tesourodireto.com.br/",
    });
    await new Promise((resolve) => setTimeout(resolve, 1500));
    const result = await page.evaluate(async (url) => {
      const response = await fetch(url, {
        headers: { Accept: "application/json" },
        credentials: "include",
      });
      const text = await response.text();
      let data = null;
      try {
        data = JSON.parse(text);
      } catch {
        return { status: response.status, error: "json inválido", len: text.length };
      }
      const wanted = new Set(["Tesouro IPCA+ 2040", "Tesouro Prefixado 2032"]);
      const items = (data.items || []).filter((item) => wanted.has(item && item.treasuryBondName));
      return { status: response.status, total: (data.items || []).length, items };
    }, DATA);
    if (result.status !== 200 || !Array.isArray(result.items) || result.items.length < 2) {
      throw new Error(
        `HTTP ${result.status} sem os dois títulos` +
          (result.error ? ` (${result.error}, ${result.len} bytes)` : ` (${result.total || 0} na lista)`)
      );
    }
    return JSON.stringify({ items: result.items });
  } finally {
    await browser.close();
  }
}

const executablePath = chromePath();
if (!executablePath) {
  console.error("Chrome ausente");
  process.exit(1);
}

const errors = [];
for (let attempt = 1; attempt <= 3; attempt++) {
  try {
    const text = await once(executablePath);
    process.stdout.write(text.endsWith("\n") ? text : text + "\n");
    process.exit(0);
  } catch (error) {
    const message = error && error.message ? error.message : String(error);
    errors.push(message);
    console.error(`tentativa ${attempt}: ${message}`);
  }
}
console.error(errors.join(" | "));
process.exit(1);
