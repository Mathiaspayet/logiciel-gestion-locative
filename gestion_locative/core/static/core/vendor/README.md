# Bibliothèques JavaScript embarquées

Ces fichiers étaient auparavant chargés depuis des CDN (jsdelivr, unpkg).
Ils sont désormais servis par l'application elle-même (WhiteNoise) :

- l'interface fonctionne même si le NAS n'a pas accès à internet ;
- les versions sont figées : une mise à jour amont ne peut plus changer
  l'application sans qu'on le décide.

| Fichier | Bibliothèque | Version | Licence |
|---|---|---|---|
| `htmx-2.0.4.min.js` | htmx (`htmx.org` sur npm) | 2.0.4 | BSD Zero Clause (`htmx.LICENSE`) |
| `tailwindcss-browser-4.3.5.js` | Tailwind CSS, version navigateur (`@tailwindcss/browser`) | 4.3.5 | MIT (`tailwindcss.LICENSE`) |
| `chart-4.4.1.umd.min.js` | Chart.js (`chart.js`, fichier `dist/chart.umd.js`) | 4.4.1 | MIT (`chart.js.LICENSE`) |

## Mettre à jour une bibliothèque

```bash
npm pack htmx.org@<version>      # télécharge l'archive officielle depuis npm
tar xzf htmx.org-<version>.tgz   # puis copier package/dist/htmx.min.js ici
```

Renommer le fichier avec la nouvelle version, mettre à jour la balise
`<script>` dans les gabarits, puis lancer les tests.
