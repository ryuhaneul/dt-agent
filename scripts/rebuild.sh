#!/usr/bin/env bash
# Rebuild ductor containers without pulling new source.
# Removes build cache unused for 24 hours after a successful container swap.
#
# Use when:
#   - Dockerfile / compose.yaml changed
#   - You want to pick up new CLI tool versions (claude-code, codex, gemini-cli, grok)
#   - Dependencies in pyproject.toml changed
#
# Does NOT pull code — run scripts/update.sh for that.

set -euo pipefail

cd "$(dirname "$0")/.."

source "./scripts/_home.sh"
# Messages for a person are in the language of scripts/_home.sh (stored setting, locale, else
# English). Commands, options, paths, container names and the output of docker and git stay as
# they are.
# The host home is only read for its saved language; an unreadable repository .env is not an error here.
HOST_LANGUAGE="$(host_language "" "$(resolve_ductor_home "$PWD" 2>/dev/null || true)")"
say() { printf '%s\n' "$(host_text rebuild "$@")"; }
say_err() { say "$@" >&2; }

rebuild_text_en() {
    case "$1" in
        h_building_images) printf '%s' $'=== Building images ===' ;;
        h_recreating) printf '%s' $'=== Recreating containers ===' ;;
        h_cache) printf '%s' $'=== Cleaning build cache ===' ;;
        h_status) printf '%s' $'=== Status ===' ;;
        cache_failed) printf '%s' $'The build cache was not cleaned. The running containers are not affected.' ;;
    esac
}

rebuild_text_de() {
    case "$1" in
        h_building_images) printf '%s' $'=== Images werden gebaut ===' ;;
        h_recreating) printf '%s' $'=== Container werden neu erstellt ===' ;;
        h_cache) printf '%s' $'=== Build-Cache wird bereinigt ===' ;;
        h_status) printf '%s' $'=== Status ===' ;;
        cache_failed) printf '%s' $'Der Build-Cache wurde nicht bereinigt. Die laufenden Container sind nicht betroffen.' ;;
    esac
}

rebuild_text_es() {
    case "$1" in
        h_building_images) printf '%s' $'=== Construyendo imágenes ===' ;;
        h_recreating) printf '%s' $'=== Recreando contenedores ===' ;;
        h_cache) printf '%s' $'=== Limpiando la caché de compilación ===' ;;
        h_status) printf '%s' $'=== Estado ===' ;;
        cache_failed) printf '%s' $'No se pudo limpiar la caché de compilación. Los contenedores en ejecución no se ven afectados.' ;;
    esac
}

rebuild_text_fr() {
    case "$1" in
        h_building_images) printf '%s' $'=== Construction des images ===' ;;
        h_recreating) printf '%s' $'=== Recréation des conteneurs ===' ;;
        h_cache) printf '%s' $'=== Nettoyage du cache de build ===' ;;
        h_status) printf '%s' $'=== État ===' ;;
        cache_failed) printf '%s' $'Le cache de build n’a pas été nettoyé. Les conteneurs en cours d’exécution ne sont pas affectés.' ;;
    esac
}

rebuild_text_id() {
    case "$1" in
        h_building_images) printf '%s' $'=== Membangun image ===' ;;
        h_recreating) printf '%s' $'=== Membuat ulang kontainer ===' ;;
        h_cache) printf '%s' $'=== Membersihkan cache build ===' ;;
        h_status) printf '%s' $'=== Status ===' ;;
        cache_failed) printf '%s' $'Cache build tidak berhasil dibersihkan. Kontainer yang berjalan tidak terpengaruh.' ;;
    esac
}

rebuild_text_nl() {
    case "$1" in
        h_building_images) printf '%s' $'=== Images bouwen ===' ;;
        h_recreating) printf '%s' $'=== Containers opnieuw aanmaken ===' ;;
        h_cache) printf '%s' $'=== Buildcache opschonen ===' ;;
        h_status) printf '%s' $'=== Status ===' ;;
        cache_failed) printf '%s' $'De buildcache kon niet worden opgeschoond. De draaiende containers worden niet beïnvloed.' ;;
    esac
}

rebuild_text_pt() {
    case "$1" in
        h_building_images) printf '%s' $'=== Construindo imagens ===' ;;
        h_recreating) printf '%s' $'=== Recriando contêineres ===' ;;
        h_cache) printf '%s' $'=== Limpando o cache de build ===' ;;
        h_status) printf '%s' $'=== Estado ===' ;;
        cache_failed) printf '%s' $'O cache de build não foi limpo. Os contêineres em execução não são afetados.' ;;
    esac
}

rebuild_text_ru() {
    case "$1" in
        h_building_images) printf '%s' $'=== Сборка образов ===' ;;
        h_recreating) printf '%s' $'=== Пересоздание контейнеров ===' ;;
        h_cache) printf '%s' $'=== Очистка кэша сборки ===' ;;
        h_status) printf '%s' $'=== Состояние ===' ;;
        cache_failed) printf '%s' $'Не удалось очистить кэш сборки. Работающие контейнеры не затронуты.' ;;
    esac
}

# hangul-allowed-begin: Korean messages of rebuild.sh

rebuild_text_ko() {
    case "$1" in
        h_building_images) printf '%s' $'=== 이미지 빌드 중 ===' ;;
        h_recreating) printf '%s' $'=== 컨테이너 재생성 중 ===' ;;
        h_cache) printf '%s' $'=== 빌드 캐시 정리 중 ===' ;;
        h_status) printf '%s' $'=== 상태 ===' ;;
        cache_failed) printf '%s' $'빌드 캐시를 정리하지 못했어요. 실행 중인 컨테이너에는 영향이 없어요.' ;;
    esac
}

# hangul-allowed-end

say h_building_images
docker compose build --pull --build-arg CACHEBUST="$(date +%s)"

echo ""
say h_recreating
docker compose up -d

# CACHEBUST rebuilds the CLI layers each time, so their old cache is not reused.
# Keep cache used by builds in the last 24 hours; cleanup failure is non-fatal.
echo ""
say h_cache
docker builder prune -f --filter "until=24h" || say_err cache_failed

echo ""
say h_status
docker compose ps
