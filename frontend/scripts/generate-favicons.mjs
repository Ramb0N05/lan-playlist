// One-shot favicon generator (D-462): builds the favicon set per logo motif under
// public/favicons/{motiv}/ from the checked-in SVGs in public/logos/.
//   favicon.svg          cleaned copy of the simplified variant (root <svg> only,
//                        C2PA/metadata container removed)
//   favicon-16x16.png / favicon-32x32.png / favicon-48x48.png   from the simplified variant
//   favicon.ico          16x16 + 32x32 (from the PNGs)
//   apple-touch-icon.png 180x180 from the normal 512x512 variant (more detail)
// Tool: sharp (devDependency) for SVG->PNG, png-to-ico for the ICO container.
// All output files are committed; this script only reproduces them.
// Run: npm run generate:favicons   (terminal output in English)
import { mkdir, readFile, writeFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";
import sharp from "sharp";
import pngToIco from "png-to-ico";

const here = path.dirname(fileURLToPath(import.meta.url));
const pub = path.join(here, "..", "public");

const MOTIFS = ["playlist-moshpit", "grumpy-listener", "siren-note"];

// Strip the <metadata> container (C2PA manifest) and the c2pa namespace declaration,
// keeping the root <svg> element with its needed attributes.
function cleanSvg(svgText) {
  const rootEnd = svgText.indexOf(">");
  const rootTag = svgText.slice(0, rootEnd + 1).replace(/\s+xmlns:c2pa="[^"]*"/, "");
  const rest = svgText.slice(rootEnd + 1);
  const body = rest.replace(/<metadata>[\s\S]*?<\/metadata>/, "").replace(/<\/svg>\s*$/, "");
  return `${rootTag}${body}</svg>\n`;
}

async function main() {
  for (const motif of MOTIFS) {
    const dir = path.join(pub, "favicons", motif);
    await mkdir(dir, { recursive: true });
    const normal = await readFile(path.join(pub, "logos", `logo-${motif}.svg`), "utf8");
    const simplified = await readFile(path.join(pub, "logos", `logo-${motif}-simplified.svg`), "utf8");

    const faviconSvg = cleanSvg(simplified);
    await writeFile(path.join(dir, "favicon.svg"), faviconSvg);

    const png16 = await sharp(Buffer.from(simplified)).resize(16, 16).png().toBuffer();
    const png32 = await sharp(Buffer.from(simplified)).resize(32, 32).png().toBuffer();
    const png48 = await sharp(Buffer.from(simplified)).resize(48, 48).png().toBuffer();
    const png180 = await sharp(Buffer.from(normal)).resize(180, 180).png().toBuffer();
    await writeFile(path.join(dir, "favicon-16x16.png"), png16);
    await writeFile(path.join(dir, "favicon-32x32.png"), png32);
    await writeFile(path.join(dir, "favicon-48x48.png"), png48);
    await writeFile(path.join(dir, "apple-touch-icon.png"), png180);
    const ico = await pngToIco([png16, png32]);
    await writeFile(path.join(dir, "favicon.ico"), ico);

    console.log(`[favicons] ${motif}: favicon.svg=${faviconSvg.length}B png16=${png16.length}B png32=${png32.length}B png48=${png48.length}B png180=${png180.length}B ico=${ico.length}B`);
  }
  console.log("[favicons] done");
}

main().catch((err) => {
  console.error("[favicons] failed:", err);
  process.exit(1);
});
