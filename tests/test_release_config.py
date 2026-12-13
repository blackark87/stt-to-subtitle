from pathlib import Path
import stat
import tomllib
import unittest

from stt_to_subtitle import __version__


ROOT = Path(__file__).resolve().parents[1]


class ReleaseConfigurationTests(unittest.TestCase):
    def test_compose_builds_web_backend_and_independent_transcribers(self) -> None:
        compose = (ROOT / "compose.yaml").read_text(encoding="utf-8")
        runtime_compose = (ROOT / "compose.transcribers.yaml").read_text(
            encoding="utf-8"
        )
        workflow = (ROOT / ".github/workflows/ci.yaml").read_text(
            encoding="utf-8"
        )

        self.assertIn("dockerfile: Dockerfile.web", compose)
        self.assertIn("dockerfile: Dockerfile.backend", compose)
        self.assertNotIn("dockerfile: Dockerfile.translation", compose)
        self.assertNotIn("Dockerfile.model-runtime", compose)
        self.assertEqual(compose.count("context: ${WORKSPACE:-.}"), 2)
        self.assertIn("dockerfile: Dockerfile.model-runtime", runtime_compose)
        production_runtimes = ("hybrid", "whisperjav")
        self.assertEqual(
            runtime_compose.count("dockerfile: Dockerfile.model-runtime"),
            len(production_runtimes),
        )
        for service in production_runtimes:
            self.assertIn(f"\n  {service}:\n", runtime_compose)
        backend_dockerfile = (ROOT / "Dockerfile.backend").read_text(
            encoding="utf-8"
        )
        self.assertFalse((ROOT / "Dockerfile.translation").exists())
        runtime_dockerfile = (ROOT / "Dockerfile.model-runtime").read_text(
            encoding="utf-8"
        )
        self.assertIn("FROM ${PYTHON_IMAGE} AS api-builder", runtime_dockerfile)
        self.assertIn("FROM system AS hybrid", runtime_dockerfile)
        self.assertNotIn("hybrid-core", runtime_dockerfile)
        self.assertIn("FROM system AS whisperjav", runtime_dockerfile)
        self.assertIn(
            "ENV STT_ENABLED_BACKENDS=hybrid",
            runtime_dockerfile,
        )
        self.assertIn("COPY --from=api-builder", runtime_dockerfile)
        self.assertIn("requirements-owsm.txt", runtime_dockerfile)
        # WhisperJAV is vendored, so the image installs pinned dependencies
        # instead of cloning the upstream project.
        self.assertIn("requirements-whisperjav.txt", runtime_dockerfile)
        self.assertNotIn(
            "github.com/meizhong986/WhisperJAV",
            runtime_dockerfile,
        )
        self.assertNotIn("--extra qwen", runtime_dockerfile)
        whisperjav_requirements = (
            ROOT / "requirements-whisperjav.txt"
        ).read_text(encoding="utf-8")
        self.assertIn("ten-vad==1.0.6.8", whisperjav_requirements)
        self.assertIn("onnxruntime-gpu==1.23.2", whisperjav_requirements)
        self.assertNotIn("demucs==4.0.1", whisperjav_requirements)
        for excluded in ("faster-whisper", "ctranslate2", "auditok"):
            self.assertNotIn(f"\n{excluded}==", whisperjav_requirements)
        self.assertIn("libc++1", runtime_dockerfile)
        self.assertIn("libc++abi1", runtime_dockerfile)
        self.assertIn("from ten_vad import TenVad", runtime_dockerfile)
        self.assertIn("PYTHONPATH=/opt/stt", runtime_dockerfile)
        self.assertIn(
            "WHISPERJAV_PYTHON=/opt/venvs/whisperjav/bin/python",
            runtime_dockerfile,
        )
        self.assertIn("OWSM_PYTHON=/opt/venvs/owsm/bin/python", runtime_dockerfile)
        self.assertIn("requirements-kotoba.txt", runtime_dockerfile)
        self.assertIn("requirements-whisperx-cuda.txt", runtime_dockerfile)
        self.assertIn(
            "nvidia-npp-cu12==12.3.3.100",
            (ROOT / "requirements-whisperx-cuda.in").read_text(
                encoding="utf-8"
            ),
        )
        self.assertIn(
            "STT_BASE_URL: ${STT_BASE_URL:-}",
            compose,
        )
        self.assertNotIn("container_name:", compose)
        self.assertIn(
            "BACKEND_STATE_DIR: /var/lib/stt-data/state", compose
        )
        self.assertIn("BACKEND_WORK_DIR: /var/lib/stt-data/work", compose)
        self.assertIn("BACKEND_AUDIO_DIR: /var/lib/stt-audio", compose)
        self.assertNotIn("STT_STATE_DIR: /var/lib/stt", compose)
        self.assertNotIn("target: /var/lib/stt-work", compose)
        self.assertNotIn("target: /var/lib/stt/jobs", compose)
        self.assertNotIn("target: /var/lib/stt/incoming", compose)
        self.assertEqual(compose.count("create_host_path: false"), 2)
        self.assertNotIn("target: /var/cache/stt", compose)
        self.assertEqual(compose.count("${STT_BASE_URL:-"), 1)
        self.assertEqual(compose.count("\n      STT_API_TOKEN:"), 1)
        self.assertNotIn("BACKEND_PUID", compose)
        self.assertNotIn("BACKEND_PGID", compose)
        self.assertIn("groupadd --gid 1000 app", backend_dockerfile)
        self.assertIn("USER app", backend_dockerfile)
        self.assertNotIn("${WEB_PORT", compose)
        self.assertIn('traefik.enable: "true"', compose)
        self.assertIn("${TRAEFIK_HOST:?TRAEFIK_HOST must be set}", compose)
        self.assertIn(
            "BACKEND_FORWARDED_ALLOW_IPS: "
            '"${BACKEND_FORWARDED_ALLOW_IPS:-*}"',
            compose,
        )
        self.assertNotIn("WEB_ADMIN_PASSWORD:", compose)
        self.assertNotIn("WEB_SESSION_SECRET:", compose)
        self.assertIn(
            "traefik.http.services.stt-to-subtitle."
            'loadbalancer.server.port: "8080"',
            compose,
        )
        self.assertIn("external: true", compose)
        self.assertNotIn("packages" + ": write", workflow)
        self.assertNotIn("build-push-action", workflow)
        registry_name = "gh" + "cr.io"
        self.assertNotIn(registry_name, compose.lower())
        self.assertNotIn(registry_name, workflow.lower())

        web_dockerfile = (ROOT / "Dockerfile.web").read_text(
            encoding="utf-8"
        )
        next_config = (ROOT / "web" / "next.config.ts").read_text(
            encoding="utf-8"
        )
        next_proxy = (ROOT / "web" / "src" / "proxy.ts").read_text(
            encoding="utf-8"
        )
        api_proxy_route = (
            ROOT / "web" / "src" / "app" / "api" / "v1" / "[...path]" / "route.ts"
        ).read_text(encoding="utf-8")

        def without_comments(source: str) -> str:
            """주석은 설명이지 설정이 아니다. 단정은 실제 코드에 대해서만 한다."""
            return "\n".join(
                line
                for line in source.splitlines()
                if not line.lstrip().startswith(("//", "*", "/*"))
            )

        next_config_code = without_comments(next_config)
        next_proxy_code = without_comments(next_proxy)
        # web 은 Next.js 정적/서버 렌더만 담당한다. 파이썬·미디어 처리는 없다.
        self.assertIn("FROM ${NODE_IMAGE}", web_dockerfile)
        self.assertNotIn("python", web_dockerfile.lower())
        self.assertNotIn("ffmpeg", web_dockerfile.lower())
        self.assertNotIn("jinja", web_dockerfile.lower())
        self.assertNotIn("nginx", web_dockerfile.lower())
        self.assertIn("standalone", web_dockerfile)
        # /api/v1 만 backend 로 넘긴다. web 이 API 를 자체 구현하지 않는다.
        # rewrites 는 쓰지 않는다 — next.config 값은 빌드 시점에 구워져서
        # 컨테이너 런타임의 BACKEND_ORIGIN 이 무시된다.
        self.assertNotIn("rewrites", next_config_code)
        self.assertNotIn("BACKEND_ORIGIN", next_config_code)
        self.assertIn("process.env.BACKEND_ORIGIN", api_proxy_route)
        # nginx 가 붙이던 보안 헤더는 Next proxy 로 옮겼다.
        self.assertIn("Content-Security-Policy", next_proxy)
        self.assertIn("X-Content-Type-Options", next_proxy)
        self.assertNotIn("unsafe-inline", next_proxy_code)
        self.assertFalse((ROOT / "deploy" / "nginx").exists())
        self.assertIn("requirements-backend.txt", backend_dockerfile)
        self.assertNotIn("requirements-web.txt", backend_dockerfile)
        self.assertFalse((ROOT / "requirements-web.txt").exists())
        backend_requirements = (ROOT / "requirements-backend.txt").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("jinja2", backend_requirements.lower())
        self.assertNotIn("itsdangerous", backend_requirements.lower())
        backend_source = (
            ROOT / "src" / "stt_to_subtitle" / "backend_api.py"
        ).read_text(encoding="utf-8")
        self.assertNotIn("web_app", backend_source)
        self.assertFalse(
            (ROOT / "src" / "stt_to_subtitle" / "web_app.py").exists()
        )
        self.assertFalse(
            (ROOT / "src" / "stt_to_subtitle" / "templates").exists()
        )
        self.assertFalse(
            (ROOT / "src" / "stt_to_subtitle" / "static").exists()
        )
        self.assertIn(
            'ENTRYPOINT ["python", "-m", "stt_to_subtitle.backend_api"]',
            backend_dockerfile,
        )
        self.assertIn(
            'ENTRYPOINT ["python", "-m", "stt_to_subtitle.runtime_api"]',
            runtime_dockerfile,
        )
        self.assertIn("build_service_package.py", backend_dockerfile)
        self.assertIn("build_service_package.py", runtime_dockerfile)
        self.assertEqual(compose.count("cap_drop:"), 2)
        self.assertNotIn("depends_on:", compose)
        self.assertNotIn("condition: service_healthy", compose)

    def test_standalone_transcriber_compose_publishes_only_transcriber_apis(self) -> None:
        compose = (ROOT / "compose.transcribers.yaml").read_text(encoding="utf-8")
        example = (ROOT / ".env.transcribers.example").read_text(encoding="utf-8")

        self.assertIn("dockerfile: Dockerfile.model-runtime", compose)
        for profile in (
            "hybrid",
            "whisperjav",
        ):
            self.assertIn(f"profiles: [{profile}]", compose)
        self.assertIn("HYBRID_BIND_ADDRESS", compose)
        self.assertIn("TRANSCRIBER_ID", compose)
        self.assertIn("TRANSCRIBER_NAME", compose)
        self.assertNotIn("STT_RUNTIME_ID", compose)
        self.assertIn("STT_API_TOKEN", compose)
        model_cache_mounts = [
            line.strip()[2:]
            for line in compose.splitlines()
            if line.strip().startswith("- ") and line.strip().endswith(":/models")
        ]
        self.assertEqual(len(model_cache_mounts), 2)
        self.assertEqual(len(set(model_cache_mounts)), 2)
        self.assertIn("TMPDIR: /tmp", compose)
        self.assertNotIn("MODEL_CACHE_PATH", compose)
        self.assertNotIn("MODEL_CACHE_PATH", example)
        self.assertNotIn("OPENAI_COMPATIBLE", compose)
        self.assertNotIn("Dockerfile.web", compose)
        self.assertNotIn("Dockerfile.backend", compose)
        self.assertIn("HYBRID_TRANSCRIBER_ID=hybrid-node-01", example)
        self.assertNotIn("ollama-vram-guard", compose)

    def test_compose_launcher_uses_the_calling_non_root_account(self) -> None:
        launcher = (ROOT / "scripts/compose.sh").read_text(encoding="utf-8")

        self.assertIn("runtime_uid=$(id -u)", launcher)
        self.assertIn("runtime_gid=$(id -g)", launcher)
        self.assertIn('if [ "$runtime_uid" -eq 0 ]', launcher)
        self.assertIn('export PUID="$runtime_uid"', launcher)
        self.assertIn('export PGID="$runtime_gid"', launcher)

    def test_backend_and_gpu_monitoring_compose_are_independent(self) -> None:
        compose = (ROOT / "compose.yaml").read_text(encoding="utf-8")
        observability = (ROOT / "gpu-observability/compose.yaml").read_text(
            encoding="utf-8"
        )

        web = compose.split("\n  web:\n    platform:", 1)[1].split(
            "\n  backend:\n    platform:", 1
        )[0]
        backend = compose.split("\n  backend:\n    platform:", 1)[1].split(
            "\nnetworks:\n", 1
        )[0]
        networks = compose.rsplit("\nnetworks:\n", 1)[1]
        self.assertNotIn("depends_on:", web)
        self.assertNotIn("depends_on:", backend)
        self.assertIn("host.docker.internal:host-gateway", backend)
        self.assertIn("OLLAMA_VRAM_GUARD_BASE_URL", backend)
        self.assertIn("OLLAMA_VRAM_GUARD_TARGET_MODEL", backend)
        self.assertIn("OLLAMA_VRAM_GUARD_DRAIN_TIMEOUT_SECONDS", backend)
        self.assertIn(
            "OLLAMA_VRAM_GUARD_BASE_URL: ${OLLAMA_VRAM_GUARD_BASE_URL:-}",
            backend,
        )
        self.assertIn(
            "OLLAMA_VRAM_GUARD_TARGET_MODEL: "
            "${OLLAMA_VRAM_GUARD_TARGET_MODEL:-}",
            backend,
        )
        self.assertIn(
            "STT_BASE_URL: ${STT_BASE_URL:-}",
            backend,
        )
        self.assertIn("WEB_APP_IPV4", web)
        self.assertNotIn("RUNTIME_APP_IPV4", compose)
        self.assertNotIn("BACKEND_RUNTIME_IPV4", backend)
        self.assertNotIn("RUNTIME_NETWORK_SUBNET", networks)
        self.assertNotIn("  runtime:\n", networks)
        self.assertFalse((ROOT / "compose.gpu-monitoring.yaml").exists())
        self.assertFalse((ROOT / "scripts/compose-gpu.sh").exists())
        self.assertIn(
            "${DOCKER_HOST_BIND_ADDRESS:-172.17.0.1}", observability
        )
        self.assertIn("stt-app:", observability)
        self.assertIn(
            "ipv4_address: ${PROMETHEUS_STT_APP_IPV4:-172.24.0.4}",
            observability,
        )
        self.assertIn(
            "name: ${STT_APP_NETWORK:-stt-to-subtitle_app}",
            observability,
        )

    def test_runtime_requirements_have_no_platform_wrapper_files(self) -> None:
        self.assertTrue((ROOT / "requirements-api.txt").is_file())
        self.assertTrue((ROOT / "requirements-kotoba.txt").is_file())
        self.assertFalse((ROOT / "requirements-cuda.txt").exists())

    def test_job_detail_preserves_same_page_monocular_vr180_preview(self) -> None:
        job_detail = (
            ROOT / "web" / "src" / "app" / "jobs" / "[id]" / "page.tsx"
        ).read_text(encoding="utf-8")
        player_component = (
            ROOT / "web" / "src" / "components" / "ResultPlayer.tsx"
        ).read_text(encoding="utf-8")
        timeline_editor = (
            ROOT / "web" / "src" / "components" / "SubtitleTimelineEditor.tsx"
        ).read_text(encoding="utf-8")
        api_client = (
            ROOT / "web" / "src" / "lib" / "api.ts"
        ).read_text(encoding="utf-8")
        live_query = (
            ROOT / "web" / "src" / "lib" / "useLiveQuery.ts"
        ).read_text(encoding="utf-8")
        renderer = (ROOT / "web" / "public" / "vr180-player.js").read_text(
            encoding="utf-8"
        )
        proxy = (ROOT / "web" / "src" / "proxy.ts").read_text(
            encoding="utf-8"
        )

        self.assertIn("<ResultPlayer", job_detail)
        self.assertNotIn("href={`/vr?", job_detail)
        self.assertFalse(
            (ROOT / "web" / "src" / "app" / "vr" / "page.tsx").exists()
        )
        self.assertIn("180° 단안 미리보기", player_component)
        self.assertIn("<SubtitleTimelineEditor", job_detail)
        self.assertIn("이 위치에 새 세그먼트 추가", timeline_editor)
        self.assertIn("onPointerDown", timeline_editor)
        self.assertIn("useVirtualizer", job_detail)
        self.assertIn("compact: true", job_detail)
        self.assertIn("preview={(", job_detail)
        self.assertIn("shouldPoll", live_query)
        self.assertIn("items?compact=true", api_client)
        self.assertIn("video_u = u_eye_offset + eye_u * 0.5", renderer)
        self.assertIn("eyeOffset: 0,", renderer)
        self.assertIn(
            'eyeOffset: view.eye === "right" ? 0.5 : 0,',
            renderer,
        )
        self.assertIn("xr-spatial-tracking=(self)", proxy)

    def test_dashboard_pipeline_includes_integrated_translation_jobs(self) -> None:
        domain = (
            ROOT / "web" / "src" / "lib" / "domain.ts"
        ).read_text(encoding="utf-8")
        public_phases = domain.split(
            "export const PUBLIC_JOB_PHASES", 1
        )[1].split("];", 1)[0]

        self.assertIn('"translation",', public_phases)

    def test_project_and_package_versions_are_6_1_0(self) -> None:
        project = tomllib.loads(
            (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        )
        self.assertEqual(project["project"]["version"], "6.1.0")
        self.assertEqual(__version__, "6.1.0")


if __name__ == "__main__":
    unittest.main()
