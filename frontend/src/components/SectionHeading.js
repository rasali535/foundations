import Reveal from "./Reveal";

export default function SectionHeading({
  eyebrow,
  title,
  description,
  align = "left",
  testid,
  as: Heading = "h2",
}) {
  return (
    <div
      className={`max-w-3xl ${align === "center" ? "mx-auto text-center" : ""}`}
      data-testid={testid}
    >
      {eyebrow && (
        <Reveal>
          <p className="eyebrow mb-4">{eyebrow}</p>
        </Reveal>
      )}
      <Reveal delay={0.05}>
        <Heading className="text-3xl sm:text-4xl lg:text-5xl tracking-tight leading-[1.05] font-semibold text-[#0F172A]">
          {title}
        </Heading>
      </Reveal>
      {description && (
        <Reveal delay={0.1}>
          <p className="mt-5 text-base md:text-lg text-[#475569] leading-relaxed">
            {description}
          </p>
        </Reveal>
      )}
    </div>
  );
}
