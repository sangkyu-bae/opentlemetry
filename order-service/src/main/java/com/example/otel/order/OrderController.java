package com.example.otel.order;

import com.example.otel.order.InventoryClient.ClientType;
import com.example.otel.order.InventoryClient.ManualType;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;

@RestController
public class OrderController {

    private final OrderService orderService;

    public OrderController(OrderService orderService) {
        this.orderService = orderService;
    }

    /**
     * @param client builder(기본) | raw — inventory 호출에 사용할 RestClient 생성 방식
     * @param manual otel(기본) | observation — 수동 계측 방식
     */
    @PostMapping("/orders")
    public OrderResponse place(@RequestBody OrderRequest request,
                               @RequestParam(defaultValue = "builder") String client,
                               @RequestParam(defaultValue = "otel") String manual) {
        PurchaseOrder order = orderService.place(request.productId(), request.quantity(),
                ClientType.valueOf(client.toUpperCase()), ManualType.valueOf(manual.toUpperCase()));
        return new OrderResponse(order.getId(), order.getStatus());
    }

    public record OrderRequest(Long productId, long quantity) {
    }

    public record OrderResponse(Long id, String status) {
    }
}
