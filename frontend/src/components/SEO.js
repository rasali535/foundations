import { useEffect } from "react";
import { useLocation } from "react-router-dom";
import { SITE } from "../data/site";
import { PAGES, fullTitle, buildSchema } from "../data/seo";
const upsert = (selector, tag, attrs) => {
  let el = document.head.querySelector(selector);
  if (!el) el = document.head.appendChild(document.createElement(tag));
  Object.entries(attrs).forEach(([k, v]) => el.setAttribute(k, v));
  return el;
};
export default function SEO({ title, description }) {
  const path = useLocation().pathname.replace(/(.)\/$/, "$1");
  useEffect(() => {
    const meta = PAGES[path];
    const t = fullTitle(meta?.[0] || title || SITE.name);
    const d = meta?.[1] || description || PAGES["/"][1];
    const url = SITE.canonicalUrl + path;
    document.title = t;
    upsert('meta[name="description"]', "meta", { name: "description", content: d });
    upsert('link[rel="canonical"]', "link", { rel: "canonical", href: url });
    [["og:title", t], ["og:description", d], ["og:url", url]].forEach(([p, v]) =>
      upsert(`meta[property="${p}"]`, "meta", { property: p, content: v }));
    if (meta) upsert("#fca-schema-org", "script", { id: "fca-schema-org", type: "application/ld+json" }).textContent = JSON.stringify(buildSchema(path));
  }, [path, title, description]);
  return null;
}