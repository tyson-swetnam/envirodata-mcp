# Data use and Terms

EnviroData-NM data are provided by NHNM and its data partners under the site's
[Terms & Conditions](https://envirodata-nm.unm.edu/terms). Using them through an AI agent doesn't change
those terms.

## What the Terms say

Quoted from the Terms page (as of 2026-12-02; the site's page is authoritative):

> *"Under no circumstances are data to be distributed in any fashion to outside parties, please refer all
> requests for the data to original owner/creator of the data resource as reflected in the metadata."*

> *"These data are strictly "on loan" and should be considered "works in progress"."*

> *"The burden for determining fitness for use lies entirely with the user."*

> *"Information is added and changed periodically, and data may become out-of-date quickly."*

> *"[The data] does not constitute an official opinion by NHNM or our data partners, nor will it, by
> itself, meet any regulatory requirements."*

> *"These data should not be regarded as a substitute for on-site surveys required for environmental
> assessments."*

> *"Absence of evidence is NOT evidence of absence."*

> *"To ensure accurate application of data, tabular and narrative components must be evaluated in
> conjunction with spatial components. Failure to do so constitutes a misuse of the data."*

## How the server applies them

| Requirement | What the server does |
|---|---|
| No redistribution | It is a **per-user live proxy**: every data result comes from a live request made for that call. It mirrors nothing and caches no rows, features, images or files. Only layer metadata is kept in memory (and, if you opt in, on disk) |
| On loan, may be out of date | Every data result carries `meta.retrieved_at`, a one-line `caveat` and the full `meta.disclaimer` |
| Absence is not evidence | When nothing is found, results add an `absence_note`, and the agent is told to pass it on |
| Credit the source | `meta.provenance` names each layer and its original source links. The agent is told to cite *"EnviroData-NM (NHNM/UNM)"* and the retrieval date |
| Not regulatory | Descriptions and the disclaimer point to the NMDGF Environmental Review Tool ([nmert.org](https://nmert.org)) for official review |
| Personal data | Layers that may name private individuals carry a `personal_data_note` |
| Polite access | About 1 request per second shared across processes, a per-call request budget, and retries only for safe requests |

The caveat that comes with every data result:

> EnviroData-NM (NHNM/UNM) data, provided as is: not regulatory, may be out of date, and absence of
> records is not evidence of absence. Do not redistribute.

## What you should do

- **Keep the caveat** with any answer you share.
- **Don't redistribute** rows, features, maps or files to outside parties. Refer data requests to the
  original data owner named in the layer's description.
- **Use results promptly**; data can go out of date quickly.
- **Use official tools for official work.** For project review, use the NMDGF Environmental Review Tool.
- **Saved files are for your own use.** The `<file>.provenance.json` sidecar records where each file came
  from and under which terms.

## Distribution

The source code is public under the BSD 3-Clause license and contains no EnviroData-NM data: site content,
captures and recorded responses are kept out of the repository. The package is not published to PyPI, and
each user runs their own copy of the server. Before any shared or hosted deployment, NHNM is being asked
whether that is acceptable under the Terms.

The software license does not extend to the data. Data accessed through the server remain subject to the
EnviroData-NM Terms.
