// 실험 016: 웹 요청이 띄운 프로세스를 기록하는 OTel Java Agent 확장. agent 모드에서만 쓴다.
// API 는 모두 agent 안에 있어서 jar 에 넣지 않는다 (compileOnly)
dependencies {
    compileOnly(platform(libs.otel.instrumentation.bom))
    compileOnly(libs.otel.javaagent.extension.api)
    compileOnly(libs.otel.instrumentation.api.incubator)
}
