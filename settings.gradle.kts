rootProject.name = "opentelmetry"

include("common", "order-service", "inventory-service", "notification-service")

// 실험용 모듈. 서비스 이미지를 만들 때(docker/app.Dockerfile)는 복사하지 않아서 폴더가 없다
listOf("agent-extension", "vulnerable-web").filter { file(it).isDirectory }.forEach { include(it) }
