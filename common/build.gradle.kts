plugins {
    `java-library`
}

dependencies {
    // 비즈니스/수동 계측 코드는 OTel API에만 의존한다 (SDK 의존 금지, CLAUDE.md 3절)
    api("io.opentelemetry:opentelemetry-api")
    compileOnly("org.springframework.boot:spring-boot-starter-web")
    // 실험 005: micrometer 모드 전용 Sampler (SDK 가 classpath 에 있을 때만 활성화, 업무 코드는 SDK 의존 금지)
    compileOnly("io.opentelemetry:opentelemetry-sdk-trace")
}
