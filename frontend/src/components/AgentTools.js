import { useWebMCP } from "use-webmcp-tool";
import { SITE, SERVICES, COURSES } from "../data/site";

const EMPTY_SCHEMA = { type: "object", properties: {}, additionalProperties: false };

export default function AgentTools() {
  useWebMCP({
    name: "foundations_list_services",
    description: "List the public counselling, workplace wellness, EAP, psychosocial risk, training and team-building services offered by Foundations Counselling Academy in Botswana.",
    inputSchema: EMPTY_SCHEMA,
    annotations: { readOnlyHint: true },
    execute: () => ({
      organisation: SITE.name,
      services: SERVICES.map(({ slug, title, category, short, bullets }) => ({
        slug, title, category, description: short, offerings: bullets,
      })),
    }),
  });

  useWebMCP({
    name: "foundations_search_services",
    description: "Search public Foundations Counselling Academy services by topic or need. Returns service descriptions and enquiry links; it does not make bookings or submit enquiries.",
    inputSchema: {
      type: "object",
      properties: {
        query: { type: "string", description: "A service topic or need, such as couples counselling, EAP, burnout, psychosocial risk or team building.", minLength: 2, maxLength: 120 },
      },
      required: ["query"],
      additionalProperties: false,
    },
    annotations: { readOnlyHint: true },
    execute: ({ query }) => {
      const q = typeof query === "string" ? query.trim().toLowerCase() : "";
      if (q.length < 2 || q.length > 120) return { error: "Enter a search phrase between 2 and 120 characters." };
      const matches = SERVICES.filter((service) =>
        [service.title, service.category, service.short, service.long, ...(service.bullets || [])].join(" ").toLowerCase().includes(q)
      );
      return {
        query,
        matches: matches.map(({ slug, title, short, bullets }) => ({
          slug, title, description: short, offerings: bullets,
          url: SITE.canonicalUrl + "/services/" + slug,
        })),
        enquiryUrl: SITE.canonicalUrl + "/contact",
        resultCount: matches.length,
      };
    },
  });

  useWebMCP({
    name: "foundations_list_learning_programmes",
    description: "List the public online learning programmes described on the Foundations Counselling Academy website.",
    inputSchema: EMPTY_SCHEMA,
    annotations: { readOnlyHint: true },
    execute: () => ({
      programmes: COURSES.map(({ slug, title, category, level, duration, cpd, summary }) => ({
        slug, title, category, level, duration, cpd, description: summary,
        url: SITE.canonicalUrl + "/learning/" + slug,
      })),
    }),
  });

  useWebMCP({
    name: "foundations_get_contact_details",
    description: "Get the public contact details and office hours for Foundations Counselling Academy. This tool cannot access confidential client, counselling, HR or booking records.",
    inputSchema: EMPTY_SCHEMA,
    annotations: { readOnlyHint: true },
    execute: () => ({
      organisation: SITE.name,
      email: SITE.email,
      phone: SITE.phone,
      whatsapp: SITE.whatsapp,
      address: SITE.address,
      openingHours: SITE.hours,
      contactPage: SITE.canonicalUrl + "/contact",
      whatsappUrl: "https://wa.me/" + SITE.whatsapp.replace(/\D/g, ""),
    }),
  });

  return null;
}
