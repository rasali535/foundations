import { renderToString } from "react-dom/server";
import { StaticRouter, Routes, Route } from "react-router-dom";
import Layout from "../src/components/Layout";
import NotFound from "../src/pages/NotFound";
import Home from "../src/pages/Home";
import Counselling from "../src/pages/Counselling";
import CorporateWellness from "../src/pages/CorporateWellness";
import TrainingTeamBuilding from "../src/pages/TrainingTeamBuilding";
import Learning from "../src/pages/Learning";
import CoursePreview from "../src/pages/CoursePreview";
import Resources from "../src/pages/Resources";
import About from "../src/pages/About";
import Contact from "../src/pages/Contact";
import Privacy from "../src/pages/Privacy";
import Terms from "../src/pages/Terms";
import Cookies from "../src/pages/Cookies";
import Disclaimer from "../src/pages/Disclaimer";
import Refunds from "../src/pages/Refunds";
import Services from "../src/pages/Services";
import ServiceDetail from "../src/pages/ServiceDetail";
import Approach from "../src/pages/Approach";
import Industries from "../src/pages/Industries";
import Impact from "../src/pages/Impact";
import Team from "../src/pages/Team";
export * from "../src/data/seo";
export { SITE } from "../src/data/site";
export const render = (url) => renderToString(
  <StaticRouter location={url}>
    <Routes><Route element={<Layout />}>
      <Route path="/" element={<Home />} />
      <Route path="/counselling" element={<Counselling />} />
      <Route path="/corporate-wellness" element={<CorporateWellness />} />
      <Route path="/training-team-building" element={<TrainingTeamBuilding />} />
      <Route path="/learning" element={<Learning />} />
      <Route path="/learning/:slug" element={<CoursePreview />} />
      <Route path="/resources" element={<Resources />} /><Route path="/about" element={<About />} />
      <Route path="/contact" element={<Contact />} /><Route path="/privacy" element={<Privacy />} />
      <Route path="/terms" element={<Terms />} /><Route path="/cookies" element={<Cookies />} />
      <Route path="/disclaimer" element={<Disclaimer />} /><Route path="/refunds" element={<Refunds />} />
      <Route path="/services" element={<Services />} /><Route path="/services/:slug" element={<ServiceDetail />} />
      <Route path="/approach" element={<Approach />} /><Route path="/industries" element={<Industries />} />
      <Route path="/impact" element={<Impact />} /><Route path="/team" element={<Team />} />
      <Route path="*" element={<NotFound />} />
    </Route></Routes>
  </StaticRouter>
);