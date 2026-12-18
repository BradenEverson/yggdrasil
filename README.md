<p align="center">
  <img src="assets/ygg.svg" alt="Yggdrasil logo" width="240">
</p>

<h1 align="center">yggdrasil</h1>

<p align="center">A LoRa mesh sensor network for forest health monitoring :D</p>

Yggdrasil is a low-power mesh of environmental sensor nodes. Each node samples temperature, humidity, pressure, gas resistance, and any other modular sensor readings, batches them, and forwards them hop-by-hop toward a root hub. The hub streams the data upstream, where it is joined with weather and satellite data to build a digital shadow of forest health. The main goal is to predict microecosystem areas of interest that may be showing early signs of drought, invasive species, or fire.

## Main Subdirectories

| Directory | Description |
| --- | --- |
| [`yggdrasil/`](yggdrasil) | Core protocol library: network and application packets, routing / forwarding tables, link layer, priority message queues for each neighbor. |
| [`runtimes/stm32/`](runtimes/stm32) | Bare-metal sensor node firmware in pure Zig for the STM32F446 (Nucleo-F446RE) and STM32U073. Includes a small HAL (GPIO, I2C, UART, RCC, RTC, low-power) and drivers for the RYLR896 LoRa module, BME688 environmental sensor, and INA260 power monitor. |
| [`jetson/`](jetson) | Python hub that runs on a Jetson Nano: drives the RYLR896 radio, acts as the mesh root, and logs readings to CSV or streams them in batched binary frames over a websocket. Also contains a websocket relay between the hub and ROSIE. |
| [`sim/`](sim) | Simulated deployment: runs the node runtime and the hub's protocol library over a modeled LoRa channel with Havenwoods weather and fire/drought/flood events, streaming through the same CSV/websocket output as the Jetson. |
| [`rosie/`](rosie) | Digital shadow/twin pipeline: reads the hub stream from the relay, and pulls Open-Meteo weather and Sentinel-2 imagery / vegetation indices for the monitored region of interest. |

## Data flow

```
   Sensor Network 
        ||  
        \/
    Jetson hub 
        ||  
        \/
  Dashboard/Relay
        /\
        ||
        \/
       ROSIE 
```

