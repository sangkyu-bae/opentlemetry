// 실험 017: 컨테이너와 k8s 에 올릴, 일부러 취약하게 만든 Spring Boot 앱. 실험용 VM 안에서만 띄운다
apply(plugin = "org.springframework.boot")

dependencies {
    implementation("org.springframework.boot:spring-boot-starter-web")
}
