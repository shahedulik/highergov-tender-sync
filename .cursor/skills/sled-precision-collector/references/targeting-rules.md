# Targeting rules (`v18.0-sled-precision`)

NAICS default: `541511,541512,611420,611430,541519,518210`.
- Core: `541511`, `541512`, `611420`
- Conditional training `611430`: only with an IT/AI/Data/Cyber/CS/LMS training keyword
- Conditional infra `541519`, `518210`: only with a positive-lane keyword and zero hardware/E-Rate/OEM hits

## Positive lanes
**OmniSmartLMS:** learning management system, lms, elearning, e-learning, online tutoring, etutoring, scorm, xapi, elearning course development

**Custom Apps:** custom software development, custom application development, custom database, web portal, legacy system modernization, application modernization, database modernization, compliance database, workflow automation, track and trace, intake portal, licensing portal, certification portal, grant management portal, constituent portal, public records portal

**Web & WCAG:** website redesign, content migration, website hosting and maintenance, wcag, wcag 2.1, wcag 2.2, ada website compliance, ada compliance website, section 508 remediation, digital accessibility, drupal, wordpress, mobile application development, ui and ux redesign, ui/ux redesign

**Data & API:** electronic data transfer, api integration, api development, systems integration, middleware development, data migration, data pipeline, etl, analytics dashboard, outcomes monitoring dashboard, open data portal, reporting portal, data analytics

**Applied AI:** ai chatbot, self-service chatbot, generative ai, virtual assistant, decision support, decision support system, document intelligence, intelligent document processing, retrieval-augmented generation, ai pilot, ai prototype, predictive analytics, ai workflow

**Cloud/QA/IT Training:** full-stack development, agile software development, cloud-native, qa automation, automated software testing, software maintenance and support, power bi training, applied ai workshop, computer science educator training, computer science training, cybersecurity awareness training, data analytics training

## Notice skip (full-text)
rfi, request for information, sources sought, sources-sought, presolicitation, pre-solicitation, market research, draft rfp, draft solicitation, notice of intent, intent to sole source, sole source, single source, single feasible source, brand name only, authorized reseller, award notice, contract closeout, closeout, nofo, grant, forecast, board agenda, school board minutes, budget signal, special notice, justification, auction, surplus sale, sale of

NYC PASSPort Y-code: `\b\d{4,6}Y\d{3,5}\b`

OmniSmartLMS sole-brand rescue: drop is only `sole source` / `single source` / `brand name only` AND title matches OmniSmartLMS (`learning management system`, `lms`, `elearning`, `e-learning`, `online tutoring`, `etutoring`). Set `lms_challenge`. Do not rescue award, closeout, RFI, grant, Y-code, or OEM reseller.

## Set-asides
Hard-drop: wosb, edwosb, women-owned, woman-owned, 100% mwbe, 100% mbe, mwbe set-aside, mbe set-aside, mwbe only, mbe only, 8(a), hubzone, gsa hacs, seaport-nxg, its87, non-profit only, nonprofit only, for-profit ineligible, nonprofits only

Portal-check (do not auto-drop): bare HigherGov `SDVOSBC` / `SBA`. Store `portal_verify_set_aside`.

## Security / ops (full-text)
tx-ramp level ii, tx-ramp level 2, fedramp, govramp, top secret, facility clearance, soc 2 type 2, soc 2 type ii, $25m cyber, $25,000,000 cyber, hard mail only, sealed mail only, hard copy only, no electronic submissions, secretary of state registration required at submission

## Vertical COTS (full-text)
cmms, fmis, rmis, cad/avl, scada, cadd, emr, ehr, electronic health, judicial case management, esri utility network, hospital competency, space occupancy, prison pharmacy, medicaid i-dd, broadcast mam, mobile ad attribution, treasury management, fleet management, no custom development, custom development will not be considered, cots only, commercial off-the-shelf only

## OEM / E-Rate
Full-text: cisco, rubrik, atlassian, microsoft unified, clearview, magnet forensics, wabco, civicplus, altera, e-rate, erate, usac, form 470

Category 1 / Category 2: drop only when paired with e-rate, erate, usac, internal connections, switches, cabling, wireless access, broadband, telecom

## Hardware (title, or full-text after purchase of|supply of|procurement of|furnish and deliver)
microsoft surface, surface pro, surface laptop (never bare `surface`), firewall equipment, network switches, wireless access points, battery backup, ipad, ipads, printers, audio visual, avoip, kiosks, drones, robotics supplies, laptops, desktops, chromebooks, monitors, toner, cabling

## Clinical / K-12 (exact full-text phrases only)
dialectical behavior, physical restraint, seclusion and timeout, early literacy, reading intervention, k-12 reading, gifted and talented, probation officer, adult protective, guardianship, arc-pa

Never bare `reading`, `literacy`, or `timeout`.

## Title-scoped trade (blocked unless title also matches a positive lane)
construction, roof, roofing, roof replacement, surveying, pharmacy, dental, legal services, security guards, armed guards, guard services, hvac, boiler, chiller, paving, asphalt, concrete, plumbing, excavation, demolition, sewer, wastewater, stormwater, water main, bridge, highway, sidewalk, elevator, fencing, painting, masonry, carpentry, flooring, switchgear, generator, vehicles, trucks, school bus, transit bus, ambulance, tractor, furniture, uniforms, janitorial, custodial, landscaping, mowing, tree removal

## Full-text noise
staking, brownfields, snow removal, road salt, dining, food service, cafeteria, meals, snacks, concession, surplus, auction, nitrogen, trailer, tree corridor, mural, advertising agency, insurance broker, rate study, ammunition

## Budget sanity insurance exclusion (±70 chars)
insurance, liability, bond, bonding, coverage, umbrella, workers comp, errors and omissions, indemnif, policy limit, surety
