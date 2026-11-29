🛠️ Protocole d'Affichage & de Livraison (Anti-Bug)

Pour éviter les erreurs de rendu, la troncature de l'interface et les régressions silencieuses, je respecte strictement ces règles :

1. Limite de Caractères dans le Chat :
   • Jamais plus de 5 300 caractères par bloc de code affiché dans le texte.
   • Pour les fichiers complets (> 5 300 caractères), génération et livraison directe sous forme de fichiers complets téléchargeables, sans jamais tronquer ni résumer le code.
2. Atomicité :
   • Une fonction n'est jamais coupée en deux entre deux messages.
3. Syntaxe Python / JS Pure :
   • Python : zéro point-virgule (;), zéro instruction multiple par ligne, indentation exacte à 4 espaces.
   • Node.js (.mjs) : ES Modules standards (`fs`, `path`, `zlib`, `child_process`), zéro dépendance npm externe supplémentaire requise.
4. Bouton Copier :
   • Utilisation de blocs de code Markdown standards lorsqu'un extrait est affiché en chat pour garantir le fonctionnement du bouton « Copier en 1 clic ».

🧪 Protocole de Vérification Avant Livraison

5. Tests Multi-Scénarios Obligatoires :
   • Toute modification du générateur ou du pipeline est testée automatiquement sur plusieurs tailles et combinaisons de ressources (complet, ressources partielles / micro-processor seul, sans silicon, sans liquides, très grande grille >= 60x60, grille compacte <= 24x24).
6. Invariants & Respect des Ressources :
   • Vérification programmatique qu'aucun bloc posé (tourelle, mur, distribution, liquide, soin, énergie ou processeur) n'outrepasse les ressources ou capacités passées en paramètre.
   • Vérification physique des contraintes spéciales (ex. contact liquide obligatoire de l'`hyper-processor`, connectivité BFS des munitions, portées des liens).
7. Validation Binaire & Compatibilité Schéma :
   • Toute logique `.mlog` compilée est validée (zéro label `jump` non résolu, cibles dans les bornes `[0, N-1]`).
   • Tout patch binaire `.msch` (`TypeIO 7` Point2 et `TypeIO 14` `LogicBlock.compress`) est vérifié par round-trip complet (encodage + décompression + comparaison octet par octet) sans casser la validation JSON de `msch-generate`.
