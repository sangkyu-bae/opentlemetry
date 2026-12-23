import org.springframework.boot.gradle.tasks.bundling.BootJar
import org.springframework.boot.gradle.tasks.run.BootRun

plugins {
    alias(libs.plugins.spring.boot) apply false
}

/*
 * 계측 모드 (CLAUDE.md 3절)
 *   -PotelMode=micrometer (기본) : Micrometer Tracing + OTel bridge, Agent 미부착
 *   -PotelMode=agent             : OTel Java Agent만 사용, bridge/SDK 의존성 제외
 *   -PotelMode=both              : 잘못된 구성 재현용 (Agent + bridge 동시 사용)
 *   -PjdbcObservation=true       : datasource-micrometer 추가 (micrometer 모드의 JDBC span 비교용)
 */
val otelMode = (findProperty("otelMode") as String?) ?: "micrometer"
val jdbcObservation = (findProperty("jdbcObservation") as String?).toBoolean()
require(otelMode in setOf("micrometer", "agent", "both")) {
    "otelMode must be one of micrometer|agent|both but was '$otelMode'"
}
val useBridge = otelMode != "agent"
val useAgent = otelMode != "micrometer"

repositories { mavenCentral() }

val agentJar = layout.projectDirectory.file("infra/agent/opentelemetry-javaagent.jar")
val agentDownload: Configuration by configurations.creating { isTransitive = false }
dependencies { agentDownload(libs.otel.javaagent) }

tasks.register<Copy>("downloadAgent") {
    description = "OTel Java Agent jar를 infra/agent/ 로 내려받는다 (git 제외 대상)."
    from(agentDownload)
    into(agentJar.asFile.parentFile)
    rename { agentJar.asFile.name }
}

// Docker 이미지 빌드용 (docker/app.Dockerfile): Gradle 캐시에 받아 둔 agent jar 의 경로만 출력한다.
// 이미지 빌드 안에서 downloadAgent(Copy)로 만든 파일은 Docker Desktop(WSL2)에서 목록에는 보이지만 열리지 않았다.
// 그래서 캐시 원본을 셸의 cp 로 복사한다.
tasks.register("printAgentPath") {
    description = "Gradle 캐시에 있는 OTel Java Agent jar 경로를 출력한다 (Docker 빌드용)."
    val files = agentDownload
    doLast { println(files.singleFile.absolutePath) }
}

subprojects {
    apply(plugin = "java")
    group = "com.example.otel"

    extensions.configure<JavaPluginExtension> {
        toolchain.languageVersion.set(JavaLanguageVersion.of(21))
    }
    repositories { mavenCentral() }

    dependencies {
        "implementation"(platform(rootProject.libs.spring.boot.bom))
    }
    tasks.withType<Test> { useJUnitPlatform() }
    tasks.withType<JavaCompile> { options.compilerArgs.add("-parameters") }
}

val services = listOf(project(":order-service"), project(":inventory-service"), project(":notification-service"))
val jpaServices = listOf(project(":order-service"), project(":inventory-service"))
val kafkaServices = listOf(project(":order-service"), project(":notification-service"))

configure(jpaServices) {
    dependencies {
        "implementation"("org.springframework.boot:spring-boot-starter-data-jpa")
        "runtimeOnly"("org.postgresql:postgresql")
    }
}
configure(kafkaServices) {
    dependencies {
        "implementation"("org.springframework.kafka:spring-kafka")
    }
}

configure(services) {
    apply(plugin = "org.springframework.boot")

    dependencies {
        "implementation"(project(":common"))
        "implementation"("org.springframework.boot:spring-boot-starter-web")
        "implementation"("org.springframework.boot:spring-boot-starter-actuator")

        if (useBridge) {
            "implementation"("io.micrometer:micrometer-tracing-bridge-otel")
            "implementation"("io.opentelemetry:opentelemetry-exporter-otlp")
            "implementation"("io.micrometer:micrometer-registry-otlp")
        }
        if (jdbcObservation) {
            "implementation"(rootProject.libs.datasource.micrometer)
        }
        "testImplementation"("org.springframework.boot:spring-boot-starter-test")
        "testRuntimeOnly"("org.junit.platform:junit-platform-launcher")
    }

    tasks.named<BootJar>("bootJar") {
        // 모드별 jar를 나란히 두고 비교할 수 있도록 파일명에 모드를 포함
        archiveFileName.set("${project.name}-$otelMode${if (jdbcObservation) "-jdbc" else ""}.jar")
    }

    tasks.named<BootRun>("bootRun") {
        systemProperty("spring.profiles.active", otelMode)
        if (useAgent) {
            dependsOn(rootProject.tasks.named("downloadAgent"))
            jvmArgs("-javaagent:${agentJar.asFile.absolutePath}")
            environment("OTEL_SERVICE_NAME", project.name)
            environment("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4318")
            environment("OTEL_METRIC_EXPORT_INTERVAL", "10000")
        }
    }
}
