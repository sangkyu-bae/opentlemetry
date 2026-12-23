package com.example.otel.order;

import com.example.otel.order.InventoryClient.ClientType;
import com.example.otel.order.InventoryClient.ManualType;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.stereotype.Service;

@Service
public class OrderService {

    private static final Logger log = LoggerFactory.getLogger(OrderService.class);

    private final InventoryClient inventoryClient;
    private final PurchaseOrderRepository orderRepository;
    private final OrderEventPublisher eventPublisher;

    public OrderService(InventoryClient inventoryClient, PurchaseOrderRepository orderRepository,
                        OrderEventPublisher eventPublisher) {
        this.inventoryClient = inventoryClient;
        this.orderRepository = orderRepository;
        this.eventPublisher = eventPublisher;
    }

    // 원격 호출을 트랜잭션 안에 두지 않기 위해 @Transactional 을 붙이지 않는다 (save 는 repository 트랜잭션).
    public PurchaseOrder place(Long productId, long quantity, ClientType clientType, ManualType manualType) {
        boolean reserved = inventoryClient.reserve(productId, quantity, clientType, manualType);
        PurchaseOrder order = orderRepository.save(new PurchaseOrder(productId, quantity, reserved ? "PLACED" : "REJECTED"));
        eventPublisher.publish(order);
        log.info("order placed id={} productId={} status={} client={} manual={}", order.getId(), productId, order.getStatus(), clientType, manualType);
        return order;
    }
}
