import { SITE, SERVICES, COURSES } from "./site";

const B = SITE.canonicalUrl;
export const SAME_AS = [\n  "https://www.linkedin.com/company/foundations-counselling-academy/",\n];

export const PAGES = {
  "/": ["Counselling, Workplace Wellness & Training in Gaborone", "Counselling, workplace wellness (EAP), corporate training and online programmes from Gaborone, Botswana."],
  "/counselling": ["Personal & Couples Counselling", "Confidential individual, couples and family counselling in Gaborone and online."],
  "/corporate-wellness": ["Corporate Wellness, EAP & Psychosocial Risk", "Employee Assistance Programmes and ISO 45003 psychosocial risk support for organisations."],
  "/training-team-building": ["Training & Team Building", "Team building, resilience workshops and leadership development in Botswana."],
  "/learning": ["Online Programmes", "Self-paced programmes in resilience, mental health, leadership and communication."],
  "/resources": ["Resources & Wellbeing Toolkits", "Burnout recovery planners and workplace wellbeing guides."],
  "/about": ["About Us", "Who Foundations Counselling Academy is, a Pameltex Group company in Gaborone."],
  "/contact": ["Contact & Bookings", "Email, phone, address and opening hours for Foundations Counselling Academy."],
  "/services": ["Services", "All counselling, wellness, training and risk management services."],
  "/approach": ["Our Approach", "Assessment, intervention, reinforcement and reporting."],
  "/industries": ["Industries", "Sectors Foundations Counselling Academy supports."],
  "/impact": ["Impact", "The impact of our work."],
  "/team": ["Our Team", "The counsellors and staff of Foundations Counselling Academy."],
  "/privacy": ["Privacy Policy", "How we handle personal information."],
  "/terms": ["Terms of Service", "Terms for using our website and services."],
  "/cookies": ["Cookie Notice", "How this website uses cookies."],
  "/disclaimer": ["Clinical & Safety Disclaimer", "Limits of our services and what to do in an emergency."],
  "/refunds": ["Refund & Cancellation Policy", "Refund and cancellation terms."],
};
SERVICES.forEach((s) => { PAGES[`/services/${s.slug}`] = [`${s.title} | Service`, s.short]; });
COURSES.forEach((c) => { PAGES[`/learning/${c.slug}`] = [c.title, c.summary]; });

export const fullTitle = (t) => `${t} | ${SITE.name}`;

export function buildSchema(path) {
  const [title, description] = PAGES[path] || PAGES["/"];
  const url = B + path;
  const org = { "@id": `${B}/#organization` };
  const graph = [
    {
      "@type": ["Organization", "LocalBusiness"], ...org, name: SITE.name, url: B,
      description: PAGES["/"][1], logo: B + SITE.logo, image: B + SITE.logo,
      email: SITE.email, telephone: SITE.phone,
      address: { "@type": "PostalAddress", streetAddress: "Plot 18680 Khuhurutse St, Phase 2", addressLocality: "Gaborone", addressCountry: "BW" },
      openingHoursSpecification: [
        { "@type": "OpeningHoursSpecification", dayOfWeek: ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"], opens: "09:00", closes: "17:00" },
        { "@type": "OpeningHoursSpecification", dayOfWeek: "Saturday", opens: "09:00", closes: "13:00" },
      ],
      parentOrganization: { "@type": "Organization", name: "Pameltex Group" },
      contactPoint: { "@type": "ContactPoint", contactType: "customer service", email: SITE.email, telephone: SITE.phone },
      ...(SAME_AS.length && { sameAs: SAME_AS }),
    },
    { "@type": "WebSite", "@id": `${B}/#website`, url: B, name: SITE.name, publisher: org },
    { "@type": "WebPage", url, name: title, description, isPartOf: { "@id": `${B}/#website` }, about: org },
  ];
  const s = SERVICES.find((x) => path === `/services/${x.slug}`);
  if (s) graph.push({ "@type": "Service", name: s.title, description: s.short, provider: org, areaServed: "Botswana" });
  const c = COURSES.find((x) => path === `/learning/${x.slug}`);
  if (c) graph.push({ "@type": "Course", name: c.title, description: c.summary, provider: org });
  return { "@context": "https://schema.org", "@graph": graph };
}
