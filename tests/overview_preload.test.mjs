import {readFileSync} from "node:fs";
import {runInNewContext} from "node:vm";
import assert from "node:assert/strict";
import test from "node:test";

const script = readFileSync(new URL("../dashboard/public/assets/preload-overview.js", import.meta.url), "utf8");
const preview = "/api/v1/dashboard/research-data?view=preview";

function linksFor(url, mounted = false) {
  const links = [];
  const document = {
    currentScript: {dataset: {preview}},
    getElementById: () => mounted ? {hasChildNodes: () => true} : null,
    createElement: () => ({}),
    head: {append: element => links.push(element)},
  };
  runInNewContext(script, {document, location: new URL(url, "https://localhost")});
  return links;
}

test("early Overview preloads the declared preview with same-origin credentials", () => {
  for (const url of ["/", "/overview", "/overview/ideas/7", "/review/?metric=score"]) {
    const [link] = linksFor(url);
    assert.equal(link.href, preview);
    assert.equal(link.rel, "preload");
    assert.equal(link.as, "fetch");
    assert.equal(link.crossOrigin, "anonymous");
  }
});

test("other pages, legacy fragments and an already rendered app skip the early load", () => {
  for (const url of ["/messages", "/database/ideas", "/settings", "/queue", "/artifacts", "/overviewish", "/#/messages"]) {
    assert.equal(linksFor(url).length, 0);
  }
  assert.equal(linksFor("/", true).length, 0);
});
