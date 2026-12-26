// Generate static HTML and Markdown for public pages after the CRA build.
const fs = require("fs");
const path = require("path");
const esbuild = require("esbuild");
const Turndown = require("turndown");
const root = path.join(__dirname, "..");
const out = path.join(root, "build");
const bundle = path.join(__dirname, ".ssr.js");
esbuild.buildSync({
  entryPoints: [path.join(__dirname, "entry.js")], outfile: bundle, bundle: true,
  platform: "node", jsx: "automatic", loader: { ".js": "jsx", ".css": "empty" }, logLevel: "warning",
  define: { "process.env.NODE_ENV": '"production"', "process.env.REACT_APP_BACKEND_URL": '"https://api.academyfoundations.com"' },
});
const { render, PAGES, SITE, fullTitle, buildSchema } = require(bundle);
const shell = fs.readFileSync(path.join(out, "index.html"), "utf8")
  .replace(/<title>.*?<\/title>/s, "").replace(/<meta name="description"[^>]*>/, "").replace(/<noscript>.*?<\/noscript>/s, "");
const esc = (s) => s.replace(/&/g, "&amp;").replace(/"/g, "&quot;").replace(/</g, "&lt;");
const write = (file, content) => { const f = path.join(out, file); fs.mkdirSync(path.dirname(f), { recursive: true }); fs.writeFileSync(f, content); };
const page = (head, body) => shell.replace("</head>", () => head + "</head>").replace('<div id="root"></div>', () => '<div id="root">' + body + "</div>");
write("app.html", page('<title>' + SITE.name + '</title><meta name="robots" content="noindex">', ""));
const td = new Turndown({ headingStyle: "atx", bulletListMarker: "-" });
td.remove(["script", "style", "svg", "button", "form", "img"]);
for (const [route, [title, description]] of Object.entries(PAGES)) {
  const html = render(route);
  const h1 = (html.match(/<h1[\s>]/g) || []).length;
  if (h1 !== 1) throw new Error(route + " has " + h1 + " <h1> elements");
  const url = SITE.canonicalUrl + route;
  const name = route === "/" ? "index" : route.slice(1);
  const md = "/_md/" + name + ".md";
  const head = '<title>' + esc(fullTitle(title)) + '</title><meta name="description" content="' + esc(description) + '">' +
    '<link rel="canonical" href="' + url + '"><link rel="alternate" type="text/markdown" href="' + md + '">' +
    '<meta property="og:title" content="' + esc(fullTitle(title)) + '"><meta property="og:url" content="' + url + '">' +
    '<script type="application/ld+json" id="fca-schema-org">' + JSON.stringify(buildSchema(route)).replace(/</g, "\\u003c") + '</script>' +
    '<noscript><style>[style*="opacity:0"]{opacity:1!important;transform:none!important}</style></noscript>';
  write(route === "/" ? "index.html" : "_pages/" + name + ".html", page(head, html));
  const main = html.match(/<main[^>]*>(.*)<\/main>/s)[1];
  write(md.slice(1), td.turndown(main).replace(/\)\[/g, ") [") + "\n\n---\nContact: " + SITE.email + " · " + SITE.phone + " · " + SITE.address + "\n");
}
write("404.html", page('<title>Page not found | ' + SITE.name + '</title><meta name="robots" content="noindex">', render("/this-page-does-not-exist")));
// lastmod reflects the UTC date this production sitemap is generated.
const sitemapLastmod = new Date().toISOString().slice(0, 10);
write("sitemap.xml", '<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n' +
  Object.keys(PAGES).map(r => "  <url><loc>" + SITE.canonicalUrl + r + "</loc><lastmod>" + sitemapLastmod + "</lastmod></url>").join("\n") + "\n</urlset>\n");
const link = r => "- [" + PAGES[r][0] + "](" + SITE.canonicalUrl + r + "): " + PAGES[r][1];
const keys = Object.keys(PAGES);
const section = (h, test) => "## " + h + "\n\n" + keys.filter(test).map(link).join("\n") + "\n";
const company = ["/about", "/contact", "/team", "/privacy", "/terms", "/disclaimer"];
write("llms.txt", "# " + SITE.name + "\n\n> " + PAGES["/"][1] + " Email " + SITE.email + ", phone " + SITE.phone + ". Not an emergency service: in Botswana dial 999.\n\n" +
  section("Services", r => r.startsWith("/services") || ["/counselling", "/corporate-wellness", "/training-team-building"].includes(r)) +
  section("Online programmes", r => r.startsWith("/learning")) + section("About and legal", r => company.includes(r)));
fs.unlinkSync(bundle);
console.log("Pre-rendered " + keys.length + " pages");
