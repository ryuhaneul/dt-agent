#!/usr/bin/env bash
# Update ductor: switch to a release tag + rebuild + restart.
# Removes build cache unused for 24 hours after a successful container swap.
# Usage: ./scripts/update.sh [vX.Y.Z]
# Without a tag, select the latest vX.Y.Z release tag.
#
# Safety notes:
#   - Running container keeps using the baked image until swap.
#   - `docker compose build` builds a new image without touching the running
#     container (no downtime during build).
#   - `docker compose up -d` swaps the container (seconds of downtime).
#     In-flight background tasks are killed; Telegram messages queue up on
#     Telegram's side and are redelivered after startup.
#   - Session state (sessions.json, tasks.json, cron_jobs.json, .cli-auth/)
#     is persisted via the /ductor volume, so nothing is lost.
#
# This script warns if there are in-flight tasks and asks for confirmation
# before the container swap.
#
# A build that ended without a swap is recorded in the Git directory. A later run for the
# same release offers to swap to that image instead of building again. Run one build or
# swap command at a time in a checkout.

set -euo pipefail

cd "$(dirname "$0")/.."

CONTAINER="ductor-bot"
source "./scripts/_home.sh"
DUCTOR_HOME="$(resolve_ductor_home "$PWD")"

# Messages for a person are in the language of scripts/_home.sh (stored setting, locale, else
# English). Commands, options, paths, container names and the output of docker and git stay as
# they are.
HOST_LANGUAGE="$(host_language "" "$DUCTOR_HOME")"
say() { printf '%s\n' "$(host_text update "$@")"; }
say_err() { say "$@" >&2; }

update_text_en() {
    case "$1" in
        err_local_changes) printf '%s' $'Error: local changes detected. Commit or stash before updating.' ;;
        err_usage) printf '%s' $'Usage: ./scripts/update.sh [vX.Y.Z]' ;;
        err_no_release) printf '%s' $'Error: no release tag (vX.Y.Z) was found after fetching origin.' ;;
        err_no_tag) printf '%s' $'Error: release tag not found after fetching origin: {1}' ;;
        h_current) printf '%s' $'=== Current HEAD ===' ;;
        h_pulling) printf '%s' $'=== Pulling upstream ===' ;;
        target_release) printf '%s' $'Release: {1}' ;;
        up_to_date) printf '%s' $'Already on this release.' ;;
        prompt_rebuild) printf '%s' $'Rebuild anyway? [y/N] ' ;;
        new_commits) printf '%s' $'New commits:' ;;
        removed_commits) printf '%s' $'Commits not in this release:' ;;
        warn_inflight) printf '%s' $'WARN: {1} in-flight turn(s) will be interrupted.' ;;
        warn_tasks) printf '%s' $'WARN: {1} background task(s) will be killed (can be resumed after restart).' ;;
        prompt_proceed) printf '%s' $'Proceed with rebuild and restart? [y/N] ' ;;
        aborted) printf '%s' $'Aborted. Code pulled but container not rebuilt.' ;;
        prompt_swap) printf '%s' $'Swap now? Running work will be interrupted. [y/N] ' ;;
        aborted_built) printf '%s' $'The new image is built and the running container is unchanged. Run ./scripts/update.sh {1} later to swap.' ;;
        built_waiting) printf '%s' $'An image built for this release is not running yet.' ;;
        prompt_swap_built) printf '%s' $'Swap to it now without rebuilding? [y/N] ' ;;
        h_building) printf '%s' $'=== Building new image ===' ;;
        h_swapping) printf '%s' $'=== Swapping container ===' ;;
        h_gateway) printf '%s' $'=== Updating web chat gateway ===' ;;
        gateway_failed) printf '%s' $'The web chat gateway was not updated. Run python3 scripts/webchat.py up to retry.' ;;
        h_cache) printf '%s' $'=== Cleaning build cache ===' ;;
        h_status) printf '%s' $'=== Status ===' ;;
        cache_failed) printf '%s' $'The build cache was not cleaned. The running containers are not affected.' ;;
    esac
}

update_text_de() {
    case "$1" in
        err_local_changes) printf '%s' $'Fehler: Lokale Änderungen gefunden. Committe oder stashe sie vor dem Update.' ;;
        err_usage) printf '%s' $'Aufruf: ./scripts/update.sh [vX.Y.Z]' ;;
        err_no_release) printf '%s' $'Fehler: Nach dem Abrufen von origin wurde kein Release-Tag (vX.Y.Z) gefunden.' ;;
        err_no_tag) printf '%s' $'Fehler: Release-Tag nach dem Abrufen von origin nicht gefunden: {1}' ;;
        h_current) printf '%s' $'=== Aktueller HEAD ===' ;;
        h_pulling) printf '%s' $'=== Änderungen werden geholt ===' ;;
        target_release) printf '%s' $'Release: {1}' ;;
        up_to_date) printf '%s' $'Bereits auf diesem Release.' ;;
        prompt_rebuild) printf '%s' $'Trotzdem neu bauen? [y/N] ' ;;
        new_commits) printf '%s' $'Neue Commits:' ;;
        removed_commits) printf '%s' $'Commits, die in diesem Release fehlen:' ;;
        warn_inflight) printf '%s' $'WARNUNG: {1} laufende Antwort(en) werden unterbrochen.' ;;
        warn_tasks) printf '%s' $'WARNUNG: {1} Hintergrundaufgabe(n) werden beendet (nach dem Neustart fortsetzbar).' ;;
        prompt_proceed) printf '%s' $'Neu bauen und neu starten? [y/N] ' ;;
        aborted) printf '%s' $'Abgebrochen. Code geholt, aber Container nicht neu gebaut.' ;;
        prompt_swap) printf '%s' $'Jetzt austauschen? Laufende Arbeit wird unterbrochen. [y/N] ' ;;
        aborted_built) printf '%s' $'Das neue Image ist gebaut und der laufende Container bleibt unverändert. Führe später ./scripts/update.sh {1} aus, um ihn auszutauschen.' ;;
        built_waiting) printf '%s' $'Ein für dieses Release gebautes Image läuft noch nicht.' ;;
        prompt_swap_built) printf '%s' $'Jetzt ohne Neubau darauf wechseln? [y/N] ' ;;
        h_building) printf '%s' $'=== Neues Image wird gebaut ===' ;;
        h_swapping) printf '%s' $'=== Container wird ausgetauscht ===' ;;
        h_gateway) printf '%s' $'=== Webchat-Gateway wird aktualisiert ===' ;;
        gateway_failed) printf '%s' $'Das Webchat-Gateway konnte nicht aktualisiert werden. Führe python3 scripts/webchat.py up erneut aus.' ;;
        h_cache) printf '%s' $'=== Build-Cache wird bereinigt ===' ;;
        h_status) printf '%s' $'=== Status ===' ;;
        cache_failed) printf '%s' $'Der Build-Cache wurde nicht bereinigt. Die laufenden Container sind nicht betroffen.' ;;
    esac
}

update_text_es() {
    case "$1" in
        err_local_changes) printf '%s' $'Error: hay cambios locales. Haz commit o stash antes de actualizar.' ;;
        err_usage) printf '%s' $'Uso: ./scripts/update.sh [vX.Y.Z]' ;;
        err_no_release) printf '%s' $'Error: no se encontró ninguna etiqueta de versión (vX.Y.Z) tras descargar de origin.' ;;
        err_no_tag) printf '%s' $'Error: no se encontró la etiqueta de versión tras descargar de origin: {1}' ;;
        h_current) printf '%s' $'=== HEAD actual ===' ;;
        h_pulling) printf '%s' $'=== Descargando cambios ===' ;;
        target_release) printf '%s' $'Versión: {1}' ;;
        up_to_date) printf '%s' $'Ya está en esta versión.' ;;
        prompt_rebuild) printf '%s' $'¿Reconstruir de todos modos? [y/N] ' ;;
        new_commits) printf '%s' $'Commits nuevos:' ;;
        removed_commits) printf '%s' $'Commits que no están en esta versión:' ;;
        warn_inflight) printf '%s' $'AVISO: {1} turno(s) en curso se interrumpirán.' ;;
        warn_tasks) printf '%s' $'AVISO: {1} tarea(s) en segundo plano se terminarán (se pueden reanudar tras el reinicio).' ;;
        prompt_proceed) printf '%s' $'¿Continuar con la reconstrucción y el reinicio? [y/N] ' ;;
        aborted) printf '%s' $'Cancelado. Código descargado, pero el contenedor no se reconstruyó.' ;;
        prompt_swap) printf '%s' $'¿Sustituir ahora? El trabajo en curso se interrumpirá. [y/N] ' ;;
        aborted_built) printf '%s' $'La imagen nueva está construida y el contenedor en ejecución sigue igual. Ejecuta ./scripts/update.sh {1} más tarde para sustituirlo.' ;;
        built_waiting) printf '%s' $'Una imagen construida para esta versión aún no está en ejecución.' ;;
        prompt_swap_built) printf '%s' $'¿Sustituir ahora por ella sin reconstruir? [y/N] ' ;;
        h_building) printf '%s' $'=== Construyendo la imagen nueva ===' ;;
        h_swapping) printf '%s' $'=== Sustituyendo el contenedor ===' ;;
        h_gateway) printf '%s' $'=== Actualizando la pasarela del chat web ===' ;;
        gateway_failed) printf '%s' $'No se pudo actualizar la pasarela del chat web. Ejecuta python3 scripts/webchat.py up para reintentar.' ;;
        h_cache) printf '%s' $'=== Limpiando la caché de compilación ===' ;;
        h_status) printf '%s' $'=== Estado ===' ;;
        cache_failed) printf '%s' $'No se pudo limpiar la caché de compilación. Los contenedores en ejecución no se ven afectados.' ;;
    esac
}

update_text_fr() {
    case "$1" in
        err_local_changes) printf '%s' $'Erreur : modifications locales détectées. Valide-les ou mets-les de côté avant la mise à jour.' ;;
        err_usage) printf '%s' $'Utilisation : ./scripts/update.sh [vX.Y.Z]' ;;
        err_no_release) printf '%s' $'Erreur : aucune étiquette de version (vX.Y.Z) trouvée après la récupération depuis origin.' ;;
        err_no_tag) printf '%s' $'Erreur : étiquette de version introuvable après la récupération depuis origin : {1}' ;;
        h_current) printf '%s' $'=== HEAD actuel ===' ;;
        h_pulling) printf '%s' $'=== Récupération des changements ===' ;;
        target_release) printf '%s' $'Version : {1}' ;;
        up_to_date) printf '%s' $'Déjà sur cette version.' ;;
        prompt_rebuild) printf '%s' $'Reconstruire quand même ? [y/N] ' ;;
        new_commits) printf '%s' $'Nouveaux commits :' ;;
        removed_commits) printf '%s' $'Commits absents de cette version :' ;;
        warn_inflight) printf '%s' $'ATTENTION : {1} tour(s) en cours seront interrompus.' ;;
        warn_tasks) printf '%s' $'ATTENTION : {1} tâche(s) de fond seront arrêtées (reprise possible après le redémarrage).' ;;
        prompt_proceed) printf '%s' $'Reconstruire et redémarrer ? [y/N] ' ;;
        aborted) printf '%s' $'Annulé. Code récupéré mais conteneur non reconstruit.' ;;
        prompt_swap) printf '%s' $'Remplacer maintenant ? Le travail en cours sera interrompu. [y/N] ' ;;
        aborted_built) printf '%s' $'La nouvelle image est construite et le conteneur en cours reste inchangé. Lance ./scripts/update.sh {1} plus tard pour le remplacer.' ;;
        built_waiting) printf '%s' $'Une image construite pour cette version n’est pas encore en service.' ;;
        prompt_swap_built) printf '%s' $'La mettre en service maintenant sans reconstruire ? [y/N] ' ;;
        h_building) printf '%s' $'=== Construction de la nouvelle image ===' ;;
        h_swapping) printf '%s' $'=== Remplacement du conteneur ===' ;;
        h_gateway) printf '%s' $'=== Mise à jour de la passerelle du chat web ===' ;;
        gateway_failed) printf '%s' $'La passerelle du chat web n’a pas été mise à jour. Relance python3 scripts/webchat.py up.' ;;
        h_cache) printf '%s' $'=== Nettoyage du cache de build ===' ;;
        h_status) printf '%s' $'=== État ===' ;;
        cache_failed) printf '%s' $'Le cache de build n’a pas été nettoyé. Les conteneurs en cours d’exécution ne sont pas affectés.' ;;
    esac
}

update_text_id() {
    case "$1" in
        err_local_changes) printf '%s' $'Kesalahan: ada perubahan lokal. Commit atau stash sebelum memperbarui.' ;;
        err_usage) printf '%s' $'Penggunaan: ./scripts/update.sh [vX.Y.Z]' ;;
        err_no_release) printf '%s' $'Kesalahan: tidak ada tag rilis (vX.Y.Z) setelah mengambil dari origin.' ;;
        err_no_tag) printf '%s' $'Kesalahan: tag rilis tidak ditemukan setelah mengambil dari origin: {1}' ;;
        h_current) printf '%s' $'=== HEAD saat ini ===' ;;
        h_pulling) printf '%s' $'=== Mengambil pembaruan ===' ;;
        target_release) printf '%s' $'Rilis: {1}' ;;
        up_to_date) printf '%s' $'Sudah di rilis ini.' ;;
        prompt_rebuild) printf '%s' $'Tetap bangun ulang? [y/N] ' ;;
        new_commits) printf '%s' $'Commit baru:' ;;
        removed_commits) printf '%s' $'Commit yang tidak ada di rilis ini:' ;;
        warn_inflight) printf '%s' $'PERINGATAN: {1} giliran yang sedang berjalan akan terputus.' ;;
        warn_tasks) printf '%s' $'PERINGATAN: {1} tugas latar belakang akan dihentikan (dapat dilanjutkan setelah restart).' ;;
        prompt_proceed) printf '%s' $'Lanjutkan bangun ulang dan restart? [y/N] ' ;;
        aborted) printf '%s' $'Dibatalkan. Kode sudah diambil, tetapi kontainer belum dibangun ulang.' ;;
        prompt_swap) printf '%s' $'Ganti sekarang? Pekerjaan yang sedang berjalan akan terputus. [y/N] ' ;;
        aborted_built) printf '%s' $'Image baru sudah dibangun dan kontainer yang berjalan tetap seperti semula. Jalankan ./scripts/update.sh {1} nanti untuk menggantinya.' ;;
        built_waiting) printf '%s' $'Image yang dibangun untuk rilis ini belum dijalankan.' ;;
        prompt_swap_built) printf '%s' $'Ganti ke image itu sekarang tanpa membangun ulang? [y/N] ' ;;
        h_building) printf '%s' $'=== Membangun image baru ===' ;;
        h_swapping) printf '%s' $'=== Mengganti kontainer ===' ;;
        h_gateway) printf '%s' $'=== Memperbarui gateway chat web ===' ;;
        gateway_failed) printf '%s' $'Gateway chat web tidak berhasil diperbarui. Jalankan kembali python3 scripts/webchat.py up.' ;;
        h_cache) printf '%s' $'=== Membersihkan cache build ===' ;;
        h_status) printf '%s' $'=== Status ===' ;;
        cache_failed) printf '%s' $'Cache build tidak berhasil dibersihkan. Kontainer yang berjalan tidak terpengaruh.' ;;
    esac
}

update_text_nl() {
    case "$1" in
        err_local_changes) printf '%s' $'Fout: lokale wijzigingen gevonden. Commit of stash ze vóór de update.' ;;
        err_usage) printf '%s' $'Gebruik: ./scripts/update.sh [vX.Y.Z]' ;;
        err_no_release) printf '%s' $'Fout: geen releasetag (vX.Y.Z) gevonden na het ophalen van origin.' ;;
        err_no_tag) printf '%s' $'Fout: releasetag niet gevonden na het ophalen van origin: {1}' ;;
        h_current) printf '%s' $'=== Huidige HEAD ===' ;;
        h_pulling) printf '%s' $'=== Wijzigingen ophalen ===' ;;
        target_release) printf '%s' $'Release: {1}' ;;
        up_to_date) printf '%s' $'Al op deze release.' ;;
        prompt_rebuild) printf '%s' $'Toch opnieuw bouwen? [y/N] ' ;;
        new_commits) printf '%s' $'Nieuwe commits:' ;;
        removed_commits) printf '%s' $'Commits die niet in deze release zitten:' ;;
        warn_inflight) printf '%s' $'WAARSCHUWING: {1} lopende beurt(en) worden onderbroken.' ;;
        warn_tasks) printf '%s' $'WAARSCHUWING: {1} achtergrondtaak/-taken worden beëindigd (hervatbaar na de herstart).' ;;
        prompt_proceed) printf '%s' $'Doorgaan met opnieuw bouwen en herstarten? [y/N] ' ;;
        aborted) printf '%s' $'Afgebroken. Code opgehaald, maar container niet opnieuw gebouwd.' ;;
        prompt_swap) printf '%s' $'Nu vervangen? Lopend werk wordt onderbroken. [y/N] ' ;;
        aborted_built) printf '%s' $'Het nieuwe image is gebouwd en de draaiende container blijft ongewijzigd. Voer later ./scripts/update.sh {1} uit om hem te vervangen.' ;;
        built_waiting) printf '%s' $'Een voor deze release gebouwd image draait nog niet.' ;;
        prompt_swap_built) printf '%s' $'Nu daarop overschakelen zonder opnieuw te bouwen? [y/N] ' ;;
        h_building) printf '%s' $'=== Nieuw image bouwen ===' ;;
        h_swapping) printf '%s' $'=== Container vervangen ===' ;;
        h_gateway) printf '%s' $'=== Webchatgateway bijwerken ===' ;;
        gateway_failed) printf '%s' $'De webchatgateway kon niet worden bijgewerkt. Voer python3 scripts/webchat.py up opnieuw uit.' ;;
        h_cache) printf '%s' $'=== Buildcache opschonen ===' ;;
        h_status) printf '%s' $'=== Status ===' ;;
        cache_failed) printf '%s' $'De buildcache kon niet worden opgeschoond. De draaiende containers worden niet beïnvloed.' ;;
    esac
}

update_text_pt() {
    case "$1" in
        err_local_changes) printf '%s' $'Erro: há alterações locais. Faça commit ou stash antes de atualizar.' ;;
        err_usage) printf '%s' $'Uso: ./scripts/update.sh [vX.Y.Z]' ;;
        err_no_release) printf '%s' $'Erro: nenhuma tag de versão (vX.Y.Z) encontrada após baixar de origin.' ;;
        err_no_tag) printf '%s' $'Erro: tag de versão não encontrada após baixar de origin: {1}' ;;
        h_current) printf '%s' $'=== HEAD atual ===' ;;
        h_pulling) printf '%s' $'=== Baixando alterações ===' ;;
        target_release) printf '%s' $'Versão: {1}' ;;
        up_to_date) printf '%s' $'Já está nesta versão.' ;;
        prompt_rebuild) printf '%s' $'Reconstruir mesmo assim? [y/N] ' ;;
        new_commits) printf '%s' $'Novos commits:' ;;
        removed_commits) printf '%s' $'Commits que não estão nesta versão:' ;;
        warn_inflight) printf '%s' $'AVISO: {1} turno(s) em andamento serão interrompidos.' ;;
        warn_tasks) printf '%s' $'AVISO: {1} tarefa(s) em segundo plano serão encerradas (podem ser retomadas após o reinício).' ;;
        prompt_proceed) printf '%s' $'Continuar com a reconstrução e o reinício? [y/N] ' ;;
        aborted) printf '%s' $'Cancelado. Código baixado, mas o contêiner não foi reconstruído.' ;;
        prompt_swap) printf '%s' $'Trocar agora? O trabalho em andamento será interrompido. [y/N] ' ;;
        aborted_built) printf '%s' $'A nova imagem está construída e o contêiner em execução permanece igual. Execute ./scripts/update.sh {1} mais tarde para trocá-lo.' ;;
        built_waiting) printf '%s' $'Uma imagem construída para esta versão ainda não está em execução.' ;;
        prompt_swap_built) printf '%s' $'Trocar para ela agora sem reconstruir? [y/N] ' ;;
        h_building) printf '%s' $'=== Construindo a nova imagem ===' ;;
        h_swapping) printf '%s' $'=== Trocando o contêiner ===' ;;
        h_gateway) printf '%s' $'=== Atualizando o gateway do chat web ===' ;;
        gateway_failed) printf '%s' $'O gateway do chat web não foi atualizado. Execute python3 scripts/webchat.py up para tentar novamente.' ;;
        h_cache) printf '%s' $'=== Limpando o cache de build ===' ;;
        h_status) printf '%s' $'=== Estado ===' ;;
        cache_failed) printf '%s' $'O cache de build não foi limpo. Os contêineres em execução não são afetados.' ;;
    esac
}

update_text_ru() {
    case "$1" in
        err_local_changes) printf '%s' $'Ошибка: есть локальные изменения. Закоммить или спрячь их перед обновлением.' ;;
        err_usage) printf '%s' $'Использование: ./scripts/update.sh [vX.Y.Z]' ;;
        err_no_release) printf '%s' $'Ошибка: после получения из origin не найдено ни одного тега релиза (vX.Y.Z).' ;;
        err_no_tag) printf '%s' $'Ошибка: после получения из origin тег релиза не найден: {1}' ;;
        h_current) printf '%s' $'=== Текущий HEAD ===' ;;
        h_pulling) printf '%s' $'=== Получение изменений ===' ;;
        target_release) printf '%s' $'Релиз: {1}' ;;
        up_to_date) printf '%s' $'Уже на этом релизе.' ;;
        prompt_rebuild) printf '%s' $'Всё равно пересобрать? [y/N] ' ;;
        new_commits) printf '%s' $'Новые коммиты:' ;;
        removed_commits) printf '%s' $'Коммиты, которых нет в этом релизе:' ;;
        warn_inflight) printf '%s' $'ВНИМАНИЕ: активных ходов будет прервано: {1}.' ;;
        warn_tasks) printf '%s' $'ВНИМАНИЕ: фоновых задач будет остановлено: {1} (после перезапуска их можно возобновить).' ;;
        prompt_proceed) printf '%s' $'Продолжить пересборку и перезапуск? [y/N] ' ;;
        aborted) printf '%s' $'Отменено. Код получен, но контейнер не пересобран.' ;;
        prompt_swap) printf '%s' $'Заменить сейчас? Текущая работа будет прервана. [y/N] ' ;;
        aborted_built) printf '%s' $'Новый образ собран, а работающий контейнер остаётся прежним. Позже выполни ./scripts/update.sh {1} для замены.' ;;
        built_waiting) printf '%s' $'Образ, собранный для этого релиза, ещё не запущен.' ;;
        prompt_swap_built) printf '%s' $'Заменить на него сейчас без пересборки? [y/N] ' ;;
        h_building) printf '%s' $'=== Сборка нового образа ===' ;;
        h_swapping) printf '%s' $'=== Замена контейнера ===' ;;
        h_gateway) printf '%s' $'=== Обновление шлюза веб-чата ===' ;;
        gateway_failed) printf '%s' $'Не удалось обновить шлюз веб-чата. Повтори команду python3 scripts/webchat.py up.' ;;
        h_cache) printf '%s' $'=== Очистка кэша сборки ===' ;;
        h_status) printf '%s' $'=== Состояние ===' ;;
        cache_failed) printf '%s' $'Не удалось очистить кэш сборки. Работающие контейнеры не затронуты.' ;;
    esac
}

# hangul-allowed-begin: Korean messages of update.sh

update_text_ko() {
    case "$1" in
        err_local_changes) printf '%s' $'오류: 로컬 변경 사항이 있어요. 업데이트 전에 커밋하거나 stash 하세요.' ;;
        err_usage) printf '%s' $'사용법: ./scripts/update.sh [vX.Y.Z]' ;;
        err_no_release) printf '%s' $'오류: origin 에서 받은 뒤에도 릴리스 태그(vX.Y.Z)가 없어요.' ;;
        err_no_tag) printf '%s' $'오류: origin 에서 받은 뒤에도 릴리스 태그를 찾지 못했어요: {1}' ;;
        h_current) printf '%s' $'=== 현재 HEAD ===' ;;
        h_pulling) printf '%s' $'=== 업스트림에서 가져오는 중 ===' ;;
        target_release) printf '%s' $'릴리스: {1}' ;;
        up_to_date) printf '%s' $'이미 이 릴리스예요.' ;;
        prompt_rebuild) printf '%s' $'그래도 다시 빌드할까요? [y/N] ' ;;
        new_commits) printf '%s' $'새 커밋:' ;;
        removed_commits) printf '%s' $'이 릴리스에 없는 커밋:' ;;
        warn_inflight) printf '%s' $'경고: 진행 중인 턴 {1}개가 중단돼요.' ;;
        warn_tasks) printf '%s' $'경고: 백그라운드 작업 {1}개가 종료돼요 (재시작 후 이어서 실행할 수 있어요).' ;;
        prompt_proceed) printf '%s' $'다시 빌드하고 재시작할까요? [y/N] ' ;;
        aborted) printf '%s' $'중단했어요. 코드는 가져왔지만 컨테이너는 다시 빌드하지 않았어요.' ;;
        prompt_swap) printf '%s' $'지금 교체할까요? 진행 중인 작업이 끊겨요 [y/N] ' ;;
        aborted_built) printf '%s' $'새 이미지는 빌드됐고 실행 중인 컨테이너는 그대로예요. 나중에 ./scripts/update.sh {1} 을 다시 실행해 교체하세요.' ;;
        built_waiting) printf '%s' $'이 릴리스로 빌드된 이미지가 아직 실행되지 않았어요.' ;;
        prompt_swap_built) printf '%s' $'다시 빌드하지 않고 지금 그 이미지로 교체할까요? [y/N] ' ;;
        h_building) printf '%s' $'=== 새 이미지 빌드 중 ===' ;;
        h_swapping) printf '%s' $'=== 컨테이너 교체 중 ===' ;;
        h_gateway) printf '%s' $'=== 웹챗 게이트웨이 갱신 중 ===' ;;
        gateway_failed) printf '%s' $'웹챗 게이트웨이를 갱신하지 못했어요. python3 scripts/webchat.py up 을 다시 실행하세요.' ;;
        h_cache) printf '%s' $'=== 빌드 캐시 정리 중 ===' ;;
        h_status) printf '%s' $'=== 상태 ===' ;;
        cache_failed) printf '%s' $'빌드 캐시를 정리하지 못했어요. 실행 중인 컨테이너에는 영향이 없어요.' ;;
    esac
}

# hangul-allowed-end


count_inflight_turns() {
    python3 - "$1" <<'PY'
import json, sys
try:
    with open(sys.argv[1]) as file:
        data = json.load(file)
    turns = data.get("turns", data) if isinstance(data, dict) else data
    print(len(turns) if isinstance(turns, (list, dict)) else 0)
except Exception:
    print(0)
PY
}

count_running_tasks() {
    python3 - "$1" <<'PY'
import json, sys
try:
    with open(sys.argv[1]) as file:
        data = json.load(file)
    tasks = data.get('tasks', data) if isinstance(data, dict) else data
    running = [t for t in tasks if isinstance(t, dict) and t.get('status') == 'running']
    print(len(running))
except Exception:
    print(0)
PY
}

webchat_profile_enabled() {
    [[ -f .env ]] || return 1
    awk -v apostrophe="'" '
        /^[[:space:]]*(export[[:space:]]+)?COMPOSE_PROFILES[[:space:]]*=/ {
            sub(/^[^=]*=[[:space:]]*/, "")
            quote = substr($0, 1, 1)
            if (quote == "\"" || quote == apostrophe) {
                value = substr($0, 2)
                end = index(value, quote)
                profiles = end && substr(value, end + 1) ~ /^[[:space:]]*(#.*)?$/ \
                    ? substr(value, 1, end - 1) : ""
            } else {
                sub(/[[:space:]]+#.*$/, "")
                profiles = $0
            }
        }
        END {
            count = split(profiles, items, ",")
            for (i = 1; i <= count; i++) {
                if (items[i] ~ /^[[:space:]]*webchat[[:space:]]*$/) exit 0
            }
            exit 1
        }
    ' .env
}

# ID of the image that the bot container's image name points to now.
bot_image_id() {
    local name
    name=$(docker inspect "$CONTAINER" --format '{{.Config.Image}}' 2>/dev/null) || return 1
    [[ -n "$name" ]] || return 1
    docker image inspect "$name" --format '{{.Id}}' 2>/dev/null
}

built_marker_path() {
    local git_dir
    git_dir=$(git rev-parse --git-dir 2>/dev/null) || return 1
    [[ -n "$git_dir" ]] || return 1
    printf '%s/dt-agent-update-built' "$git_dir"
}

# Record the image built from REMOTE. Nothing is recorded when the checkout was not at REMOTE
# right before the build ($1) or is not now, or when the image cannot be identified.
record_built_image() {
    local head image_id marker
    head=$(git rev-parse HEAD 2>/dev/null) || return 0
    [[ "$1" == "$REMOTE" && "$head" == "$REMOTE" ]] || return 0
    image_id=$(bot_image_id) || return 0
    [[ -n "$image_id" ]] || return 0
    marker=$(built_marker_path) || return 0
    printf '%s %s\n' "$REMOTE" "$image_id" > "$marker" || true
}

# True when the recorded image was built from REMOTE, the bot image name still points to it
# and the bot container runs another image.
built_image_waiting() {
    local marker commit image_id current running
    marker=$(built_marker_path) || return 1
    [[ -f "$marker" ]] || return 1
    read -r commit image_id < "$marker" || return 1
    [[ "$commit" == "$REMOTE" && -n "$image_id" ]] || return 1
    current=$(bot_image_id) || return 1
    [[ "$current" == "$image_id" ]] || return 1
    running=$(docker inspect "$CONTAINER" --format '{{.Image}}' 2>/dev/null) || return 1
    [[ -n "$running" && "$running" != "$image_id" ]]
}

# The steps after a build: swap the containers, refresh the gateway, clean the build cache.
swap_and_finish() {
    local gateway_failed=0 status=0
    echo ""
    say h_swapping
    docker compose up -d

    if webchat_profile_enabled; then
        echo ""
        say h_gateway
        if ! python3 scripts/webchat.py up </dev/null; then
            say_err gateway_failed
            gateway_failed=1
        fi
    fi

    # CACHEBUST rebuilds the CLI layers each time, so their old cache is not reused.
    # Keep cache used by builds in the last 24 hours; cleanup failure is non-fatal.
    echo ""
    say h_cache
    docker builder prune -f --filter "until=24h" || say_err cache_failed

    echo ""
    say h_status
    docker compose ps || status=$?
    if ((gateway_failed)); then
        exit 1
    fi
    exit "$status"
}

RELEASE_PATTERN='^v[0-9]+\.[0-9]+\.[0-9]+$'
if (( $# > 1 )) || { (( $# == 1 )) && [[ ! "$1" =~ $RELEASE_PATTERN ]]; }; then
    say_err err_usage
    exit 2
fi

# 1. Check clean working tree
if ! git diff --quiet || ! git diff --cached --quiet; then
    say err_local_changes
    git status --short
    exit 1
fi

say h_current
git log -1 --oneline

echo ""
say h_pulling
git fetch origin
git fetch origin 'refs/tags/v*:refs/tags/v*'
ORIGIN_TAGS=$(git ls-remote --tags --refs origin 'v*')

origin_has_tag() {
    [[ "$ORIGIN_TAGS"$'\n' == *$'\t'"refs/tags/$1"$'\n'* ]]
}

if (( $# == 1 )); then
    TARGET=$1
    if ! origin_has_tag "$TARGET" || ! git rev-parse -q --verify "refs/tags/$TARGET^{commit}" >/dev/null; then
        say_err err_no_tag "$TARGET"
        exit 1
    fi
else
    TAGS=$(git tag --list 'v*' --sort=-v:refname)
    TARGET=""
    while IFS= read -r tag; do
        if [[ "$tag" =~ $RELEASE_PATTERN ]] && origin_has_tag "$tag"; then
            TARGET=$tag
            break
        fi
    done <<< "$TAGS"
    if [[ -z "$TARGET" ]]; then
        say_err err_no_release
        exit 1
    fi
fi

LOCAL=$(git rev-parse HEAD)
REMOTE=$(git rev-parse "refs/tags/$TARGET^{commit}")
say target_release "$TARGET"

if [ "$LOCAL" = "$REMOTE" ]; then
    say up_to_date
    if built_image_waiting; then
        say built_waiting
        INFLIGHT_COUNT=$(count_inflight_turns "$DUCTOR_HOME/inflight_turns.json")
        RUNNING_TASKS=$(count_running_tasks "$DUCTOR_HOME/tasks.json")
        if [ "$INFLIGHT_COUNT" -gt 0 ]; then
            say warn_inflight "$INFLIGHT_COUNT"
        fi
        if [ "$RUNNING_TASKS" -gt 0 ]; then
            say warn_tasks "$RUNNING_TASKS"
        fi
        read -rp "$(host_text update prompt_swap_built)" yn
        if [[ "$yn" =~ ^[Yy]$ ]]; then
            swap_and_finish
        fi
    fi
    read -rp "$(host_text update prompt_rebuild)" yn
    [[ "$yn" =~ ^[Yy]$ ]] || exit 0
else
    if (( $(git rev-list --count "$LOCAL..$REMOTE") > 0 )); then
        say new_commits
        git log --oneline "$LOCAL..$REMOTE"
    fi
    if (( $(git rev-list --count "$REMOTE..$LOCAL") > 0 )); then
        say removed_commits
        git log --oneline "$REMOTE..$LOCAL"
    fi
    echo ""
    git checkout --no-overwrite-ignore --detach "refs/tags/$TARGET"
fi

# 2. Warn about in-flight tasks
if docker inspect "$CONTAINER" &>/dev/null; then
    INFLIGHT_FILE="$DUCTOR_HOME/inflight_turns.json"
    TASKS_FILE="$DUCTOR_HOME/tasks.json"

    if [ -f "$INFLIGHT_FILE" ]; then
        INFLIGHT_COUNT=$(count_inflight_turns "$INFLIGHT_FILE")
        if [ "$INFLIGHT_COUNT" -gt 0 ]; then
            echo ""
            say warn_inflight "$INFLIGHT_COUNT"
        fi
    fi

    if [ -f "$TASKS_FILE" ]; then
        RUNNING_TASKS=$(count_running_tasks "$TASKS_FILE")
        if [ "$RUNNING_TASKS" -gt 0 ]; then
            say warn_tasks "$RUNNING_TASKS"
        fi
    fi

    echo ""
    read -rp "$(host_text update prompt_proceed)" yn
    [[ "$yn" =~ ^[Yy]$ ]] || { say aborted; exit 0; }
fi

# 3. Build + swap
echo ""
say h_building
HEAD_BEFORE_BUILD=$(git rev-parse HEAD 2>/dev/null) || HEAD_BEFORE_BUILD=""
docker compose build --pull --build-arg CACHEBUST="$(date +%s)"
record_built_image "$HEAD_BEFORE_BUILD"

if docker inspect "$CONTAINER" &>/dev/null; then
    INFLIGHT_COUNT=$(count_inflight_turns "$DUCTOR_HOME/inflight_turns.json")
    RUNNING_TASKS=$(count_running_tasks "$DUCTOR_HOME/tasks.json")
    if [ "$INFLIGHT_COUNT" -gt 0 ] || [ "$RUNNING_TASKS" -gt 0 ]; then
        echo ""
        if [ "$INFLIGHT_COUNT" -gt 0 ]; then
            say warn_inflight "$INFLIGHT_COUNT"
        fi
        if [ "$RUNNING_TASKS" -gt 0 ]; then
            say warn_tasks "$RUNNING_TASKS"
        fi
        read -rp "$(host_text update prompt_swap)" yn
        [[ "$yn" =~ ^[Yy]$ ]] || { say aborted_built "$TARGET"; exit 0; }
    fi
fi

swap_and_finish
