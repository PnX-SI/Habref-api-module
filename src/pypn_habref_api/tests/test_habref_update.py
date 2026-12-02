import csv
import io
import logging
import os
import tempfile
import zipfile
from contextlib import contextmanager
from unittest.mock import patch

import pytest
from sqlalchemy import inspect as sa_inspect, text
from sqlalchemy.exc import IntegrityError

from pypn_habref_api.commands.habref_v7 import table_files, base_url, apply_v07
from pypn_habref_api.commands.utils import apply_habref, import_habref
from utils_flask_sqla.referential import collect_orphan_rows, export_orphans_to_csv
from pypn_habref_api.env import db


def make_habref_zip():
    """ZIP minimal en mémoire — uniquement les en-têtes CSV, aucune ligne de données."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for config in table_files.values():
            csv_content = io.StringIO()
            writer = csv.writer(csv_content, delimiter=";")
            writer.writerow(config["table_fields"].values())
            zf.writestr(config["filename"], csv_content.getvalue().encode("utf-8"))
    buf.seek(0)
    return buf


@contextmanager
def tmp_tables():
    """Crée les tables tmp_* en copiant la structure des tables habref, et les supprime à la fin."""
    try:
        for table in table_files:
            db.session.execute(text(f"DROP TABLE IF EXISTS ref_habitats.tmp_{table}"))
            db.session.execute(
                text(
                    f"CREATE TABLE ref_habitats.tmp_{table} "
                    f"AS TABLE ref_habitats.{table} WITH NO DATA"
                )
            )
        db.session.flush()
        yield
    finally:
        for table in reversed(list(table_files.keys())):
            db.session.execute(text(f"DROP TABLE IF EXISTS ref_habitats.tmp_{table}"))
        db.session.flush()


def fill_tmp_tables_from_current():
    """Copie le contenu actuel de chaque table habref dans sa table tmp_*."""
    for table in table_files:
        db.session.execute(
            text(f"INSERT INTO ref_habitats.tmp_{table} SELECT * FROM ref_habitats.{table}")
        )
    db.session.flush()


def add_habitat_to_new_list(cd_hab):
    """Ajoute cd_hab dans une nouvelle liste d'habitats (référence hors tables HABREF)."""
    id_list = db.session.execute(
        text(
            "INSERT INTO ref_habitats.bib_list_habitat (list_name) "
            "VALUES ('test_habref_update') RETURNING id_list"
        )
    ).scalar()
    db.session.execute(
        text("INSERT INTO ref_habitats.cor_list_habitat (id_list, cd_hab) VALUES (:id_list, :cd)"),
        {"id_list": id_list, "cd": cd_hab},
    )
    db.session.flush()


def insert_fake_habitat(table, cd_hab, label):
    """Insère un habitat fictif, rattaché à une typologie existante, dans table."""
    db.session.execute(
        text(
            f"INSERT INTO ref_habitats.{table} (cd_hab, fg_validite, cd_typo, lb_code, lb_hab_fr) "
            "SELECT :cd, 'V', MIN(cd_typo), 'TEST', :label FROM ref_habitats.typoref"
        ),
        {"cd": cd_hab, "label": label},
    )


def next_cd_hab():
    return db.session.execute(text("SELECT MAX(cd_hab) + 1 FROM ref_habitats.habref")).scalar()


@pytest.mark.usefixtures("app")
class TestImportHabref:
    def test_tmp_tables_created(self):
        """import_habref crée une table tmp_* pour chaque table de table_files."""
        logger = logging.getLogger()
        zip_data = make_habref_zip()

        @contextmanager
        def fake_open_remote(url, filename, open_fct=None):
            zip_data.seek(0)
            with zipfile.ZipFile(zip_data) as zf:
                yield zf

        try:
            with patch("pypn_habref_api.commands.utils.open_remote_file", fake_open_remote):
                import_habref(
                    logger,
                    table_files=table_files,
                    schema="ref_habitats",
                    base_url=base_url,
                    num_version="07",
                    archive_name="HABREF_70.zip",
                )

            inspector = sa_inspect(db.session.connection())
            existing = inspector.get_table_names(schema="ref_habitats")
            for table in table_files:
                assert f"tmp_{table}" in existing
        finally:
            for table in reversed(list(table_files.keys())):
                db.session.execute(text(f"DROP TABLE IF EXISTS ref_habitats.tmp_{table}"))
            db.session.flush()


@pytest.mark.usefixtures("app")
class TestExportOrphans:
    def test_orphan_detected_in_csv(self):
        """Un cd_hab présent dans cor_list_habitat mais absent de tmp_habref apparaît dans le CSV."""
        orphan_cd_hab = db.session.execute(
            text("SELECT cd_hab FROM ref_habitats.habref LIMIT 1")
        ).scalar()

        with tmp_tables():
            db.session.execute(
                text(
                    "INSERT INTO ref_habitats.tmp_habref "
                    "SELECT * FROM ref_habitats.habref WHERE cd_hab != :cd"
                ),
                {"cd": orphan_cd_hab},
            )

            add_habitat_to_new_list(orphan_cd_hab)

            with tempfile.NamedTemporaryFile(suffix=".csv", delete=False) as f:
                output_path = f.name
            try:
                orphan_rows = collect_orphan_rows(
                    ref_table="habref",
                    new_ref_table="tmp_habref",
                    pk_col="cd_hab",
                    db=db,
                    schema="ref_habitats",
                    exclude_tables=list(table_files.keys()),
                )
                nb = export_orphans_to_csv(orphan_rows, output_path)
                assert nb > 0
                with open(output_path) as f:
                    rows = list(csv.DictReader(f))
                assert any(int(r["fk_value"]) == orphan_cd_hab for r in rows)
            finally:
                os.unlink(output_path)


@pytest.mark.usefixtures("app")
class TestApplyHabref:
    def test_tables_updated_and_tmp_dropped(self):
        """apply_habref remplace le contenu des tables réelles et supprime les tmp_*."""
        logger = logging.getLogger()

        count_before = db.session.execute(
            text("SELECT COUNT(*) FROM ref_habitats.habref")
        ).scalar()

        with tmp_tables():
            fill_tmp_tables_from_current()

            apply_habref(logger, table_files=table_files, schema="ref_habitats")
            db.session.flush()

            count_after = db.session.execute(
                text("SELECT COUNT(*) FROM ref_habitats.habref")
            ).scalar()
            assert count_after == count_before

            inspector = sa_inspect(db.session.connection())
            existing = inspector.get_table_names(schema="ref_habitats")
            for table in table_files:
                assert f"tmp_{table}" not in existing

    def test_rows_updated_inserted_and_deleted(self):
        """Les lignes modifiées sont mises à jour, les nouvelles ajoutées, les disparues supprimées."""
        logger = logging.getLogger()

        obsolete_cd_hab = next_cd_hab()
        insert_fake_habitat("habref", obsolete_cd_hab, "habitat obsolète")
        new_cd_hab = obsolete_cd_hab + 1
        updated_cd_hab = db.session.execute(
            text("SELECT MIN(cd_hab) FROM ref_habitats.habref")
        ).scalar()
        db.session.flush()

        with tmp_tables():
            fill_tmp_tables_from_current()
            db.session.execute(
                text("DELETE FROM ref_habitats.tmp_habref WHERE cd_hab = :cd"),
                {"cd": obsolete_cd_hab},
            )
            insert_fake_habitat("tmp_habref", new_cd_hab, "nouvel habitat")
            db.session.execute(
                text(
                    "UPDATE ref_habitats.tmp_habref SET lb_hab_fr = 'libellé modifié' WHERE cd_hab = :cd"
                ),
                {"cd": updated_cd_hab},
            )
            db.session.flush()

            apply_habref(logger, table_files=table_files, schema="ref_habitats")
            db.session.flush()

        labels = dict(
            db.session.execute(
                text(
                    "SELECT cd_hab, lb_hab_fr FROM ref_habitats.habref "
                    "WHERE cd_hab IN (:obsolete, :new, :updated)"
                ),
                {"obsolete": obsolete_cd_hab, "new": new_cd_hab, "updated": updated_cd_hab},
            ).all()
        )
        assert obsolete_cd_hab not in labels
        assert labels[new_cd_hab] == "nouvel habitat"
        assert labels[updated_cd_hab] == "libellé modifié"

        autocomplete = (
            db.session.execute(
                text(
                    "SELECT cd_hab FROM ref_habitats.autocomplete_habitat WHERE cd_hab IN (:obsolete, :new)"
                ),
                {"obsolete": obsolete_cd_hab, "new": new_cd_hab},
            )
            .scalars()
            .all()
        )
        assert autocomplete == [new_cd_hab]

    def test_referenced_row_blocks_apply(self):
        """Un cd_hab absent de la nouvelle version mais encore utilisé fait échouer apply_habref."""
        logger = logging.getLogger()

        orphan_cd_hab = next_cd_hab()
        insert_fake_habitat("habref", orphan_cd_hab, "habitat encore utilisé")
        add_habitat_to_new_list(orphan_cd_hab)

        with tmp_tables():
            fill_tmp_tables_from_current()
            db.session.execute(
                text("DELETE FROM ref_habitats.tmp_habref WHERE cd_hab = :cd"),
                {"cd": orphan_cd_hab},
            )
            db.session.flush()

            with pytest.raises(IntegrityError, match="cor_list_habitat"):
                with db.session.begin_nested():
                    apply_habref(logger, table_files=table_files, schema="ref_habitats")

            assert db.session.execute(
                text("SELECT 1 FROM ref_habitats.habref WHERE cd_hab = :cd"),
                {"cd": orphan_cd_hab},
            ).scalar()


@pytest.mark.usefixtures("app")
class TestApplyV07Command:
    def test_orphans_abort_before_any_change(self, app, tmp_path, monkeypatch):
        """apply-v07 s'arrête avec un message et le CSV des orphelins, sans rien modifier."""
        monkeypatch.chdir(tmp_path)
        orphan_cd_hab = next_cd_hab()
        insert_fake_habitat("habref", orphan_cd_hab, "habitat encore utilisé")
        add_habitat_to_new_list(orphan_cd_hab)
        updated_cd_hab = db.session.execute(
            text("SELECT MIN(cd_hab) FROM ref_habitats.habref")
        ).scalar()

        with tmp_tables():
            fill_tmp_tables_from_current()
            db.session.execute(
                text("DELETE FROM ref_habitats.tmp_habref WHERE cd_hab = :cd"),
                {"cd": orphan_cd_hab},
            )
            db.session.execute(
                text(
                    "UPDATE ref_habitats.tmp_habref SET lb_hab_fr = 'libellé modifié' "
                    "WHERE cd_hab = :cd"
                ),
                {"cd": updated_cd_hab},
            )
            db.session.flush()

            result = app.test_cli_runner().invoke(apply_v07)

            assert result.exit_code == 1
            assert "orpheline" in result.output
            with open(tmp_path / "tmp/habref/orphans_habref.csv") as f:
                rows = list(csv.DictReader(f))
            assert [(r["table_name"], int(r["fk_value"])) for r in rows] == [
                ("cor_list_habitat", orphan_cd_hab)
            ]
            assert (
                db.session.execute(
                    text("SELECT lb_hab_fr FROM ref_habitats.habref WHERE cd_hab = :cd"),
                    {"cd": updated_cd_hab},
                ).scalar()
                != "libellé modifié"
            )
            existing = sa_inspect(db.session.connection()).get_table_names(schema="ref_habitats")
            assert "tmp_habref" in existing

    def test_without_orphans_applies_changes(self, app, tmp_path, monkeypatch):
        """Sans orphelin, apply-v07 applique la nouvelle version."""
        monkeypatch.chdir(tmp_path)
        updated_cd_hab = db.session.execute(
            text("SELECT MIN(cd_hab) FROM ref_habitats.habref")
        ).scalar()

        with tmp_tables():
            fill_tmp_tables_from_current()
            db.session.execute(
                text(
                    "UPDATE ref_habitats.tmp_habref SET lb_hab_fr = 'libellé modifié' "
                    "WHERE cd_hab = :cd"
                ),
                {"cd": updated_cd_hab},
            )
            db.session.flush()

            result = app.test_cli_runner().invoke(apply_v07)

            assert result.exit_code == 0, result.output
            assert (
                db.session.execute(
                    text("SELECT lb_hab_fr FROM ref_habitats.habref WHERE cd_hab = :cd"),
                    {"cd": updated_cd_hab},
                ).scalar()
                == "libellé modifié"
            )
