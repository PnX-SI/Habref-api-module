# Mise à jour du référentiel HabRef

Scripts permettant de mettre à jour le référentiel des habitats (HabRef) vers une nouvelle version.
Cette documentation donne l'exemple pour passer à la version 7 de HabRef.

## Avant de commencer

> [!WARNING]
> La mise à jour du référentiel HabRef efface les données de la version du référentiel précédemment installée.

> [!WARNING]
> Il est fortement recommandé de **faire une sauvegarde de la base de données** avant de commencer.

## 1. Importer la nouvelle version et détecter les orphelins

Dans la première étape, il faut télécharger les données du référentiel, stocker ces dernières dans une table temporaire (ref*habitats.tmp*<num_version>). Pour cela, on lance la commande :

```bash
geonature habref import-v07
```

> [!CAUTION]
> Il se peut que certaines entrées du référentiel soient supprimées lors d'une mise à jour. Dans ce cas, le fichier `tmp/habref/orphans_habref.csv` liste l'ensemble des données dans votre base de données utilisant ces entrées HabRef.

Si la commande est relancée, les tables temporaires existantes sont automatiquement supprimées et recréées.

---

## 2. Analyser et corriger les données orphelines

Dans le cas où plusieurs données orphelines ont été détectées dans l'étape précédente, consultez le fichier `tmp/habref/orphans_habref.csv`. Pour chaque ligne de ce fichier, la valeur `fk_value` est un code habitat qui sera supprimé lors de la mise à jour.

Le CSV généré contient les colonnes suivantes :

| Colonne               | Description                                              |
| --------------------- | -------------------------------------------------------- |
| `ref_table`           | Table du référentiel concernée (ex: `habref`, `typoref`) |
| `table_name`          | Table applicative contenant la référence orpheline       |
| `schema`              | Schéma de cette table                                    |
| `fk_column`           | Colonne portant la clé étrangère                         |
| `fk_value`            | Valeur orpheline                                         |
| `nb_lignes_affectees` | Nombre de lignes concernées                              |

Vous devez décider, pour chaque cas :

- **Mettre à jour** les données concernées avec le `cd_hab` de remplacement dans la nouvelle version
- **Supprimer** les observations si elles ne peuvent plus être rattachées

---

## 3. Appliquer la mise à jour

Une fois les données orphelines corrigées, lancez la mise à jour effective du référentiel à l'aide de la commande suivante :

```bash
geonature habref apply-v07
```

Cette commande :

1. Vérifie à nouveau qu'aucune donnée orpheline ne subsiste (même contrôle que `import-v07`). S'il en reste, elle s'arrête sans rien modifier, en indiquant leur nombre, et régénère le fichier `tmp/habref/orphans_habref.csv`
2. Insère ou met à jour, table par table (tables parentes d'abord), les lignes des tables temporaires `tmp_*` dans les tables de production, en se basant sur leur clé primaire : les lignes modifiées sont mises à jour sur place, les nouvelles lignes sont ajoutées
3. Supprime des tables de production (tables enfants d'abord) les lignes absentes de la nouvelle version
4. Reconstruit la table `ref_habitats.autocomplete_habitat`
5. Supprime les tables temporaires `tmp_*`

Les contraintes de clés étrangères restent actives pendant toute l'opération : la commande ne nécessite donc pas d'être superutilisateur PostgreSQL, le propriétaire des tables du schéma `ref_habitats` suffit.

> [!WARNING]
> ⚠️ Si des données orphelines subsistent au moment du `apply-v07` (un habitat supprimé de HABREF mais encore utilisé, par exemple dans la Synthèse, Occtax, Occhab ou une liste d'habitats), la commande s'arrête avant toute modification avec le message `N valeur(s) orpheline(s) encore utilisée(s) dans vos données`. Corrigez les lignes listées dans `tmp/habref/orphans_habref.csv`, puis relancez `apply-v07` : il n'est pas nécessaire de relancer `import-v07`.
