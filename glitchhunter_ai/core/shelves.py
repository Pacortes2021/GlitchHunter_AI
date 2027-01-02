"""
Rubro con que la página muestra y filtra una oferta.

Es distinto de `classify_category`: esa función decide qué se vigila y con qué umbral, y para ella un vino
y un neumático son lo mismo ("otros"). Acá interesa que quien busca encuentre el producto en su rubro.

En español el sustantivo principal va primero ("cartera de cuero para notebook" es una cartera), así que manda
la primera palabra del título que nombra un producto. Si ninguna lo hace, vale el rubro de la tienda.
"""

from __future__ import annotations

import re
from typing import Dict, Iterable, Tuple

from glitchhunter_ai.core.categories import OTHER_CATEGORY, _normalize

# Se sube al cambiar las reglas: las publicaciones guardadas se vuelven a clasificar al arrancar
SHELF_VERSION = 1

# Palabras que nombran el producto sin ambigüedad (singular o plural da lo mismo)
_NAMES: Dict[str, str] = {
    "notebooks": "computador, all in one, pc gamer, mini pc, workstation, desktop, chromebox, notebook, laptop, macbook, thinkpad, zenbook, ideapad, vivobook, chromebook, ultrabook",
    "smartphones": "xiaomi poco, huawei nova, huawei pura, razr, realme, infinix, tecno spark, ulefone, blackview, oneplus, nokia, zte, celular basico, iphone, celular, smartphone, redmi, motorola, moto g, pixel, oppo, telefono movil",
    "tablets": "tablet, ipad, galaxy tab, kindle",
    "televisores": "smart tv, televisor, tv led, tv oled, tv qled, led tv, google tv, android tv, roku tv, oled, qled, uhd 4k, 4k uhd",
    "monitores": "monitor, monitor gamer",
    "consolas": "playstation, ps5, ps4, xbox, nintendo switch, consola",
    "smartwatch": "smartwatch, reloj inteligente, smartband, apple watch, galaxy watch, garmin, smart watch, reloj smart, reloj deportivo gps",
    "audio": (
        "altavoz, moto buds, buds, headphone, caja acustica, caja activa, radio parlante, audifono, auricular, airpods, galaxy buds, earbuds, parlante, soundbar, barra de sonido, headset, "
        "microfono, tocadiscos, tornamesa, subwoofer, home theater, minicomponente, homepod, equipo de musica, bocina"
    ),
    "componentes": (
        "tarjeta de video, geforce, rtx, radeon, ryzen, procesador intel, procesador amd, procesador, placa madre, motherboard, "
        "ssd, memoria ram, ram ddr4, ram ddr5, fuente de poder, fuente de alimentacion, gabinete gamer, "
        "refrigeracion liquida, disipador, pasta termica, cpu intel, cpu amd, cpu cooler, unidad de estado solido, "
        "disco duro, disco solido, memoria ddr4, memoria ddr5, water cooling"
    ),
    "gaming": (
        "juego fisico, nsw, sw2, juego de ps5, control inalambrico para, control inalambrico ps5, silla gaming, control para ps5, control nintendo, videojuego, ea sports, juego ps5, juego ps4, juego xbox, juego switch, juego nintendo, juego playstation, mouse, mousepad, "
        "teclado, silla gamer, volante gamer, volante logitech, volante thrustmaster, joystick, dualsense, "
        "control ps5, control ps4, control xbox, control inalambrico dualsense, control inalambrico xbox, amiibo, escritorio gamer"
    ),
    "tecnologia": (
        "anillo aro luz, anillo de luz, aro luz, osmo, radio retro, rastreador, tarjeta micro, pantalla interactiva, pantalla de proyeccion, switch de escritorio, switch gigabit, switch poe, switch administrable, luz de video, monopie, grabadora laser, docking station, docking, puntero laser, videoportero, timbre, aguja de repuesto audio, aro de luz, conector rj45, radio portatil, radio reloj, telefono inalambrico, lector de codigo, proyectores, controlador inalambrico, camara de vigilancia, impresora, multifuncional epson, multifuncional brother, multifuncional hp, multifuncional canon, escaner, proyector, telon, router, access point, repetidor wifi, repetidor de señal, "
        "camara de seguridad, camara de vigilancia, camara ip, camara digital, camara instantanea, camara para interior, "
        "camara para exterior, camara wifi, camara web, camara, webcam, videocamara, dji, gopro, drone, pendrive, disco externo, "
        "tarjeta de memoria, tarjeta memoria, micro sd, microsd, memoria flash, lente sony, lente canon, lente nikon, lente fe, "
        "objetivo, tripode, estabilizador, nas, servidor, ups, tp link, ubiquiti, hikvision, qnap, epson, brother, hewlett packard, "
        "calculadora, sumadora, telefono, citofono, walkie talkie, starlink, chromecast, apple tv, fire tv, roku, alexa, echo dot, "
        "pantalla led, rotuladora, etiquetadora, licencia, antivirus, dvr, nvr"
    ),
    "accesorios": (
        "soporte, botella de tinta, ink bottle, porta tarjeta de celular, portatarjeta de celular, repuesto control, lamina para termolaminar, funda, carcasa, case, lamina, mica, vidrio templado, cable, adaptador, protector de pantalla, cargador, power bank, "
        "powerbank, bateria externa, soporte celular, soporte tv, soporte lcd, soporte para celular, soporte monitor, "
        "base de carga, base enfriadora, base refrigerante, hub usb, hub, caja vacia, solo caja, tinta, toner, cartucho, "
        "ink cartridge, cinta tze, control remoto, lapiz optico, apple pencil, correa apple watch, correa para reloj, correa smartwatch, "
        "pila, estacion de carga, cooler para notebook, controlador argb, hub argb, bateria para notebook, bateria hp, bateria original"
    ),
    "linea_blanca": (
        "visi cooler, minibar, mini bar, refrigerador, lavadora, secadora, lavadora secadora, horno, microondas, cocina a gas, cocina electrica, cocina encimera, "
        "cocina, freezer, congelador, lavavajillas, aire acondicionado, encimera, campana, calefont, termo electrico, frigobar, "
        "visicooler, cava, lavasecadora, maquina de hielo, horno electrico, anafe, garantia extendida, side by side"
    ),
    "ropa_calzado": (
        "echarpe, headex, boina, visera, cuello polar, cubrecalzado, chaquetilla, blazers, zapatilla, zapato, bota, botin, bootie, sandalia, chala, hawaiana, zueco, clog, ballerina, balerina, mocasin, "
        "alpargata, pantufla, slipper, slip on, slide, calzado, bamers, tenis, mule, oxford mujer, polera, polo, camisa, camiseta, "
        "blusa, chaqueta, chaqueton, casaca, parka, cortaviento, rompeviento, chaleco, vest, gilet, gilete, pantalon, jeans, jean, buzo, jogger, "
        "poleron, hoodie, vestido, falda, minifalda, short, bermuda, calza, legging, leggin, peto, calcetin, calceta, "
        "panty, pantys, pijama, bata, camison, traje de bano, traje de agua, traje de surf, traje impermeable, traje, bikini, banador, trikini, gorro, "
        "gorra, jockey, beanie, sombrero, blazer, sweater, sueter, chomba, chaleca, cardigan, abrigo, tapado, trench, impermeable, polar, "
        "softshell, primera capa, enterito, pilucho, body bebe, body mujer, body, jardinera mezclilla, jardinera jeans, overol, conjunto, disfraz, delantal, "
        "cotona, uniforme, musculosa, top, crop top, bralette, bra, sosten, corpino, calzon, colaless, hipster, thong, cheeky, boxer, calzoncillo, "
        "slip hombre, slip, faja, bufanda, panuelo, pashmina, cuello polar, cuello tejido, guante de nieve, guante nieve, guante, corbata, "
        "humita, ruana, poncho, kimono, overshirt, puffer, bomber, jacket, sherpa, tejido, beatle, capa de agua, "
        "nike air, air max, air force, jordan, chuck taylor, converse, jibbitz, cordon"
    ),
    "bolsos_joyas": (
        "oakley, ray ban, arnette, candonga, topito, cartera, billetera, monedero, tarjetero, bolso, mochila, banano, bandolera, crossbody, tote, morral, maleta, maletin, "
        "neceser, necessaire, cosmetiquero, estuche, lonchera, portadocumentos, porta documentos, porta chequera, shoulder bag, "
        "reloj, lentes de sol, lentes opticos, lentes de contacto, lentes, lente de sol, lente optico, anteojos, gafas, "
        "aros, aro, argolla, pendiente, collar, gargantilla, choker, colgante, pulsera, brazalete, anillo, joya, joyeria, joyero, charm, tobillera, "
        "cinturon, cirturon, llavero, paraguas, cintillo, pinche, traba, colet, scrunchie, tiara, broche"
    ),
    "belleza": (
        "multistyler, advanced night, night repair, recortadora de barba, corta barba, labial liquido, lapiz labial, lapiz de cejas, tinta labial, tinta para labio, aceite corporal, aceite para pelo, aceite de labio, crema de manos, crema de noche, crema de dia, crema para peinar, peineta, rizador de pestana, top coat, bruma, polvo facial, set de brocha, perfume, eau de parfum, eau de toilette, edp, edt, colonia, body splash, body mist, body spray, mist corporal, mist, crema, serum, "
        "suero facial, suero antiedad, maquillaje, labial, lipstick, brillo de labios, gloss, balsamo labial, shampoo, acondicionador, mascarilla capilar, "
        "mascarilla facial, mascarilla, secador de pelo, cepillo secador, secador, alisador, ondulador, rizador, afeitadora, rasuradora, depiladora, "
        "cortapelo, corta pelo, maquina de afeitar, espuma de afeitar, esmalte, highlighter, iluminador, rubor, delineador, rimel, mascara de pestana, "
        "pestana, sombra de ojos, paleta de sombras, corrector, base liquida, base de maquillaje, base en barra, polvo compacto, perfilador, brocha para ojos, brocha maquillaje, "
        "brocha para, limpiador facial, tonico, contorno de ojos, contorno, protector solar, bloqueador, fotoprotector, desodorante, jabon, gel de ducha, "
        "exfoliante, locion, tintura, coloracion, tratamiento capilar, tratamiento, aceite capilar, oleo, ampolla, agua micelar, cushion, parche, "
        "plancha de pelo, plancha alisadora, body cream, body lotion, desmaquillante, fragancia, vela aromatica, wallflowers"
    ),
    "deportes": (
        "banco plano, banco ajustable, banco de abdominal, e bike, ebike, escaladora, home gym, banco olimpico, olympic bench, barra dominada, estacion artes marciales, schwalbe, maxxis, cinta tubular, protector de llanta de bicicleta, protector llanta bicicleta, mousse protector, shimano, sram, pinon, cassette, cambio trasero, manubrio, horquilla, neumatico mtb, neumatico bicicleta, camara bicicleta, cubre mochila, silla coleman, kit silla, bicicleta, bici, spinning, trotadora, eliptica, remadora, mancuerna, pesa, pesas, disco olimpico, barra olimpica, banco de ejercicio, carpa, "
        "saco de dormir, casco, scooter, patineta, patines, skate, longboard, kayak, balon, pelota, jersey, rodillera, codera, canillera, pedal, "
        "sillin, caramayola, porta caramayola, ciclo computador, camping, colchoneta, mat de yoga, mat yoga, raqueta, paleta de padel, pala de padel, overgrip, antiparra, "
        "baston, mosqueton, arnes, linterna, cooler, hielera, piscina, flotador, tabla de surf, tabla surf, tabla de sup, snowboard, ski, esqui, "
        "guante de golf, guante de arquero, guantes de boxeo, guantes box, maquina de ejercicio, multifuncion, proteina, whey, creatina, banda elastica, "
        "cana de pescar, carrete, silla de camping, silla de playa, quitasol, toldo, binocular, saco de boxeo, mesa de ping pong, taca taca"
    ),
    "herramientas": (
        "pulidora, fresadora, desbrozadora, cizalla, engrasadora, detector de voltaje, rectificadora, pinza makita, botadora, plana, taladro, atornillador, rotomartillo, sierra, esmeril, compresor, hidrolavadora, generador, herramienta, broca, llave de impacto, "
        "llave punta, llave torx, llave niple, llave ajustable, llave inglesa, llave stilson, llave combinada, llave allen, juego de llaves, dado, juego de dados, set de dados, "
        "alicate, martillo, destornillador, micrometro, pie de metro, huincha, tijera hojalatera, prensa, lima, lija, disco de corte, disco corte, disco flap, "
        "disco diamantado, extractor combinado, espatula, soldadora, electrodo, careta de soldar, mascara de soldar, nivel, escalera, carretilla, pistola de calor, "
        "pistola de pegamento, pistola, cortadora, lijadora, caladora, motosierra, orilladora, desmalezadora, cortadora de pasto, podadora, "
        "gata, tecle, remachadora, corchetera, corchete, multimetro, tester, caja de herramientas, caja herramientas, juego de brocas, "
        "collet, machuelo, punzon, cincel, serrucho, barra desmontar, zapato de seguridad, guante de seguridad, bomba de agua, motobomba, "
        "candado, rodillo, base articulada, broca escalonada, escuadra, chicharra"
    ),
    "construccion": (
        "grifo, monomando, marmolina, extension electrica, union, placa de union, jabonera, portarrollo, toallero, mezclador ducha, mezclador tina, mezclador lavamanos, mezclador lavaplatos, mezclador monomando, esmalte sintetico, esmalte al agua, pintura spray, spray pintura, flexible ducha, flexible agua, perfil aluminio, plancha lisa, plancha negra, plancha galvanizada, porcelanato, ceramica, gres, piso flotante, piso, piso vinilico, palillaje, griferia, lavamanos, lavaplatos, wc, inodoro, sanitario, bidet, tina, "
        "receptaculo, shower, shower door, cabina de ducha, ducha, sifon, desague, valvula, tornillo, perno, tuerca, golilla, clavo, tarugo, "
        "cerradura, bisagra, manilla, tirador, plancha osb, plancha yeso, yeso carton, plancha zinc, cemento, mortero, frague, adhesivo, sellante, silicona, "
        "barniz, pintura, latex, esmalte al agua, oleo sintetico, impermeabilizante, brocha, tubo pvc, tubo, codo, tee pvc, fitting, canaleta, "
        "interruptor, enchufe, tablero electrico, foco, ampolleta, panel led, luminaria, plafon, aplique, "
        "puerta, ventana, moldura, guardapolvo, tapacantos, terciado, ladrillo, malla, alambre, fosa septica, estanque, manguera, seca toalla, "
        "extractor de aire, cielo raso, revestimiento, papel mural, viga, listones, radier, mueble de bano, espejo de bano"
    ),
    "hogar": (
        "maquina de helado, airfryer, air fryer, armario, envase, deshidratador, calientacama, cotufera, panini, grill, jarro, pocillo, alfombrilla, bolsa reutilizable, maquina para hacer hamburguesa, enfriador de aire, waflera, alcancia, picadora, picatodo, picadota, flor decorativa, descorchador, cera aromatica, pie de arbol, cubreplumon, cubre plumon, bate y pica, batidor, formadora, meson, funda plumon, funda de plumon, funda de cojin, funda cojin, funda almohada, funda de almohada, funda colchon, funda sofa, funda de sofa, piso de bano, quitamancha, esponja, lavaloza, desinfectante, bolsa de basura, bolsa basura, virutilla, blanqueador, moledora, abridor, tapon de vino, decantador, portafiltro, silla colgante, farol, vaporera, espumadera, pinza de cocina, prensa de papa, prensa para hamburguesa, espatula para, tijera de cocina, faldon, set de bano, toalla desinfectante, body shape, piedra para pizza, flor artificial, planta artificial, silla de comedor, silla de oficina, silla ergonomica, desodorante ambiental, guarda vino, mesa plegable, tabla de planchar, estanteria, colchon, cama, divan cama, divan, box spring, sabana, almohada, plumon, cobertor, quilt, cubrecama, cubre cama, frazada, manta, topper, toalla, cortina, "
        "cojin, sofa, seccional, sillon, sitial, berger, futon, pouf, puff, poltrona, living, silla, banqueta, piso bar, mesa, escritorio, respaldo, velador, comoda, closet, "
        "ropero, estante, repisa, rack, mueble, buffet, arrimo, vitrina, librero, zapatero, organizador, alfombra, lampara, espejo, cuadro, adorno, jarron, florero, "
        "macetero, maceta, vela, marco de foto, porta retrato, difusor, esferas, arbol de navidad, guirnalda, mantel, individual, servilleta, camino de mesa, "
        "olla, sarten, bateria de cocina, cafetera, hervidor, tetera, licuadora, batidora, tostador, tostadora, sandwichera, "
        "freidora, freidora de aire, aspiradora, robot aspirador, mi robot, plancha a vapor, plancha, vaporizador, ventilador, estufa, calefactor, purificador, humidificador, deshumidificador, "
        "cuchillo, escobilla, wok, bowl, plato, fuente, contenedor, frasco, hermetico, selladora, multiolla, arrocera, comedor, vajilla, "
        "vaso, copa, taza, mug, tazon, jarra, termo, botella, botella de agua, quencher, bandeja, budinera, molde, tabla de cortar, tabla, cubierto, juego de cubiertos, cuchara, tenedor, "
        "espumador, molinillo, exprimidor, extractor de jugo, picadora, picadora de alimentos, minipimer, mini pimer, procesador de alimentos, robot de cocina, multimixer, "
        "parrilla, asador, brasero, dispensador, basurero, papelero, trapero, mopa, mop, escoba, limpiador, detergente, "
        "suavizante, cloro, papel higienico, toalla de papel, insecticida, terraza, reposera, hamaca, jardinera, set de living, juego de comedor, "
        "saco de dormir infantil, maquina de coser, cocotte, infusor, cortador, colador, rallador, pelador, sacacorchos, carro bar, "
        "perchero, colgador, caja organizadora, canasto, cesto, reloj de pared, mantequillera, azucarera, posavaso, pie de cama"
    ),
    "juguetes": (
        "titere, marioneta, ty beanie, beanie boo, funko pop, figura de accion, vinyl gold, vinyl soda, lanza agua, pistola de agua, puzzle 3d, blind box, muñeca, funko, pop animation, pop movies, pop disney, pop television, pop tv, pop heroes, pop games, pop rocks, pop marvel, pop star wars, "
        "pop deluxe, pop icons, pop sports, pop vinyl, pop, figura, peluche, juguete, muneca, muneco, barbie, lego, playset, puzzle, rompecabezas, "
        "juego de mesa, juego didactico, juego de cartas, juego infantil, bloques, auto a escala, auto de carreras, auto a control remoto, auto radio control, auto control remoto, "
        "auto de juguete, pista hot wheels, hot wheels, pista, masa play doh, play doh, nerf, slime, imanix, cartas pokemon, pokemon, triciclo, "
        "correpasillo, casa de munecas, varita, avion de papel, lanzador, camion de juguete, pizarra magica, tren electrico, bob esponja, "
        "bluey, paw patrol, resbalin, columpio, cama elastica, cama saltarina, bakugan, beyblade, transformers, playmobil"
    ),
    "bebes": (
        "toalla humeda, coche doble, coche cuna, coche travel, coche paseo, coche de paseo, coche bebe, coche, silla de auto, silla auto, silla para auto, silla de comer, silla nido, huevito, cuna, corral, "
        "moises, mamadera, chupete, panal, toallitas humedas, toalla humeda, mudador, saca leche, extractor de leche, andador, portabebe, porta bebe, "
        "gimnasio bebe, monitor de bebe, monitor bebe, bacinica, babero, mordedor, esterilizador, saltarin bebe, leche infantil, formula infantil"
    ),
    "mascotas": (
        "alimento perro, alimento gato, alimento para perro, alimento para gato, alimento master dog, alimento humedo, alimento seco, alimento economicat, mascota, "
        "arena sanitaria, arena para gato, arena gato, arena aglutinante, rascador, collar para perro, collar perro, collar isabelino, "
        "correa para perro, correa perro, cama para perro, cama perro, cama para gato, cama mascota, casa para perro, casa perro, transportadora, "
        "juguete para gato, juguete para perro, juguete perro, juguete gato, snack perro, snack gato, snack para perro, acuario, antiparasitario, comedero, bebedero"
    ),
    "automotriz": (
        "radiador, correa de distribucion, neumatico, llanta, bateria auto, bateria para auto, aceite motor, aceite de motor, lubricante, filtro de aceite, filtro aceite, filtro de aire, filtro aire, filtro combustible, "
        "pastilla de freno, amortiguador, cubre auto, cubre volante, cubre asiento, cubreasiento, radio auto, radio para auto, refrigerante, "
        "anticongelante, limpiaparabrisas, plumilla, porta equipaje, portaequipaje, porta bicicleta, moto electrica, moto, motocicleta, cuatrimoto, casco moto, casco de moto, "
        "compresor de aire auto, arrancador, cera auto, shampoo auto, shampoo para auto, aromatizante auto, espejo retrovisor, bujia, biela, inyector, tapabarros, parachoque, carburador"
    ),
    "instrumentos": (
        "parche remo, parche evans, pedalera, soporte para teclado, monitor de estudio, sistema inalambrico, guitarra, bajo electrico, bajo acustico, ukelele, piano, teclado musical, teclado casio, teclado yamaha, sintetizador, bateria acustica, "
        "bateria electronica, bateria musical, violin, viola, cello, contrabajo, saxofon, trompeta, clarinete, flauta, armonica, acordeon, "
        "metalofono, cajon peruano, bongo, conga, pandero, platillo, redoble, baqueta, uneta, cuerdas, set de cuerdas, encordado, "
        "amplificador de guitarra, amplificador, pedal de efecto, pedal de guitarra, pedal efecto, afinador, capotraste, atril, interfaz de audio, mezclador de audio, mixer, consola de audio, "
        "consola digital, consola analoga, controlador dj, caja directa, truss, controlador dmx, dmx, stand guitarra, correa guitarra, correa de guitarra, cable plug, partitura, mandolina, banjo"
    ),
    "libreria": (
        "tijera escolar, cuaderno, libreta, agenda, lapiz, boligrafo, plumon pizarra, plumon permanente, marcador, destacador, goma de borrar, corrector liquido, tempera, "
        "acuarela, acrilico, pincel, block, papel fotocopia, papel lustre, papel crepe, papel, resma, carpeta, archivador, perforadora, pegamento, "
        "stick fix, tijera, regla, transportador, compas, pizarra, sobre, etiqueta, cartulina, goma eva, silicona liquida, globo, normografo, "
        "set escolar, sacapuntas, calendario, cinta adhesiva, plasticina"
    ),
    "libros": "maxi single, single usado, cd usado, lp, vinilo, disco de vinilo, libro, novela, comic, manga tomo, enciclopedia, cuentos, biblia, diccionario",
    "vinos_licores": (
        "vino, espumante, champagne, pisco, whisky, whiskey, ron, vodka, gin, tequila, mezcal, licor, cerveza, cabernet, carmenere, merlot, "
        "chardonnay, sauvignon, syrah, pinot, malbec, coctel, aperitivo, vermut, sour"
    ),
    "alimentos": (
        "cafe en grano, cafe grano, cafe molido, cafe instantaneo, cafe tostado, leche entera, leche descremada, leche semidescremada, leche en polvo, leche condensada, leche evaporada, crema de leche, sal de mar, pan de molde, pan de pascua, pan de hamburguesa, te verde, te negro, teabag, chocolate, bombon, galleta, cereal, yogurt, queso, mantequilla con sal, mantequilla sin sal, margarina, aceite de oliva, aceite de maravilla, "
        "aceite vegetal, arroz, fideos, tallarines, salsa, atun, azucar, harina, mermelada, miel, jugo, nectar, bebida, agua mineral, "
        "papas fritas, papas, nueces, almendra, barrita, barra de cereal, barra de proteina, pollo, pavo, cerdo, salmon, jamon, salchicha, hamburguesa, "
        "vienesa, helado, postre, jalea, manjar, ensalada, palta, tomate, cebolla, sopa, legumbre, "
        "lentejas, porotos, garbanzos, capsulas de cafe, granola, avena, edulcorante, caramelo, alfajor, queque, infusion, mate, isotonica, energetica"
    ),
    "salud": (
        "cepillo electrico, repuesto de cepillo electrico, camilla, panal de adulto, panales adulto, crema topica, toalla femenina, toalla higienica, protector diario, sales de rehidratacion, comprimido, capsulas, capsula, jarabe, vitamina, omega 3, omega3, colageno, magnesio, ibuprofeno, paracetamol, preservativo, "
        "termometro, tensiometro, oximetro, nebulizador, glucometro, alcohol gel, venda, faja lumbar, silla de ruedas, muletas, baston ortopedico, "
        "andador ortopedico, melatonina, suplemento, probiotico, mg, mcg, pasta dental, cepillo dental, cepillo de dientes, enjuague bucal, toalla higienica, "
        "tampon, panal adulto, masajeador, colchoneta masajeadora, almohadilla termica, guatero, test de embarazo"
    ),
}

# Palabras sueltas que solo orientan: se usan si ninguna de las de arriba aparece
_HINTS: Dict[str, str] = {
    "tecnologia": (
        "samsung, galaxy, sandisk, kingston, logitech, wifi, bluetooth, usb, hdmi, switch, inalambrico, lector, antena, gb, tb, poe, sfp, "
        "gigabit, smart, gps, cpu, lenovo, asus, hp, dell, acer, nexxt, ugreen, belkin, memoria, disco, bateria, gabinete, controlador"
    ),
    "juguetes": "stitch, spider man, harry potter, star wars, marvel, control remoto rc, juego, disney, coleccionable, cosplay, anime",
    "ropa_calzado": "manga corta, manga larga, talla, algodon, sneaker, boot, tee, cap, pants, shirt, sandal, malla, saco, solera, body",
    "belleza": "spf, facial, corporal, capilar, piel, cabello, labios, unas, skin, hair, brocha, pinza de cejas, cepillo",
    "bolsos_joyas": "bag, correa, cuero, bolsa",
    "hogar": "plazas, king, queen, madera, vidrio, porcelana, acero inoxidable, juego de, decorativo, cocina, bano, tapa, set, soporte, extractor, lavado, cepillo, luz",
    "herramientas": "llave, extractor, punta, bomba, maquina, motor, filtro, llave de paso, kit",
    "alimentos": "cafe, leche, carne, dulce, sal, pan, pizza, pasta, fruta, papa, snack, agua, sabor, gourmet, organico",
    "mascotas": "perro, gato, pet",
    "deportes": "running, trekking, outdoor, futbol, padel, golf, gimnasio, fitness, yoga",
    "construccion": "panel, base, porta",
    "automotriz": "np, aro 15, aro 16, aro 17",
}

# Tiendas de un solo rubro: ahí el título engaña ("Animales del Mar" es un libro; "Casa Silva", un vino)
_SINGLE_SHELF_STORES: Dict[str, str] = {
    "libros": "antartica buscalibrechile",
    "vinos_licores": "lavinoteca",
    "automotriz": "sdn tiendasalfa",
    "mascotas": "petplanet",
    "bolsos_joyas": "schilling doce34 swarovski calubags kipling",
    "alimentos": "lindt",
    "salud": "farmaciamapuche",
    "belleza": "bathandbodyworks dermotienda lbel yeppo",
}

# Palabras con otro sentido según la tienda: el "parche" de una tienda de música es de batería, el "guante" de una
# ferretería es de seguridad y la "jardinera" de una de ropa se viste. Ahí manda el rubro de la tienda.
_STORE_DECIDES = (
    "body, top, polo, brocha, limpiador, tinta, toner, lapiz, adhesivo, collet, acrilico, jardinera, parche, pedal, espatula, prensa, "
    "silicona, manguera, lamina, piso, cooler, tijera, guante, casco, arnes, dado, esmalte, plancha, rodillo, compresor, puerta, plato, "
    "sobre, ampolla, gata, lima, nivel, tina, mate, fuente, cuerda, coche, corral, consola, mixer, teclado, "
    "monitor, rack, termometro, lente, beanie, traje, vestido, bota, cable, adaptador, case, malla, canasto, conjunto, papel, "
    "tratamiento, slide, slip, bebida, pistola, linterna, estanque, regla, compas, block, carpeta, pelota, camara, pila, "
    "extractor de leche, soporte, union, plana, pista, tubo, disco de corte, papa, ventilador, puff"
)

# Frases que deciden estén donde estén en el título
_DECISIVE: Dict[str, str] = {
    "juguetes": "build a bear, de juguete, juguete",
    "mascotas": "para mascota, para perro, para gato, mascota",
    "bebes": "para coche de bebe",
}

# Rubro de la tienda cuando el título no nombra el producto ("Nike Tiempo Streetgato")
_STORE_SHELF: Dict[str, str] = {
    "ropa_calzado": (
        "nike converse crocs melissa stevemadden reebok levis vans calvinklein tommy lacoste americaneagle asics columbia caterpillar "
        "patagonia underarmour havaianas hushpuppieskids bamers mashini zooyork fashionspark thenorthface marmot umbro kotting roly surprice "
        "ash bananarepublic brooksbrothers dcshoes globe guess jayson kannu magriffe mauiandsons mcgregor potros rapsodia ripcurl rusty stoked "
        "gap ugg victoriassecret volcom wa2 kliper colloky ficcus zapatos dolly theline velez privilege womensecret oneill trial umbrale "
        "mountainhardwear palmers perryellis hit hm newman ferouch coliseum raindoor lippi hollyconcept sparta adidas puma"
    ),
    "bolsos_joyas": "todomoda totto jansport headchile",
    "juguetes": "weplay ansaldo toyng",
    "construccion": "mk chilemat construplaza mimbral",
    "herramientas": "marsella herramientastotal dimarine treck maxservice",
    "hogar": "kitchencenter portomenaje tramontina cannonhome rosen flex oster casaideas karcher delonghi sharkninja bbqgrill clubsoftys",
    "linea_blanca": "electrolux mademsa fensa",
    "belleza": "dbs blushbar esika",
    "salud": "drsimi novasalud cotidian",
    "instrumentos": "audiomusica promusic",
    "libreria": "dimeiggs",
    "alimentos": "santaisabel jumbo juanvaldez marleycoffee adagio",
    "vinos_licores": "santarita",
    "deportes": "doite oxford mammut coleman",
    "tecnologia": "epson tecnomas sandos wei pcexpress pcfactory spdigital myshop ascparts vantek sony solotodo",
}


def _stem(word: str) -> str:
    """Singular y plural iguales: 'pañales' y 'pañal', 'chocolates' y 'chocolate'."""
    if len(word) > 3 and word.endswith("s"):
        word = word[:-1]
    return word[:-1] if len(word) > 3 and word.endswith("e") else word


def _stems(text: str) -> str:
    return " ".join(_stem(w) for w in _WORDS_RE.findall(_normalize(text)))


def _alternation(words: Iterable[str]) -> "re.Pattern[str]":
    # Las más largas primero: "bateria de cocina" gana a "bateria" y "silla gamer" a "silla"
    return re.compile(r"\b(" + "|".join(re.escape(w) for w in sorted(words, key=len, reverse=True)) + r")\b")


def _compile(table: Dict[str, str]) -> Tuple["re.Pattern[str]", Dict[str, str]]:
    shelf_of: Dict[str, str] = {}
    for shelf, words in table.items():
        for word in words.split(","):
            shelf_of.setdefault(_stems(word), shelf)
    return _alternation(shelf_of), shelf_of


_WORDS_RE = re.compile(r"[a-z0-9]+")
_NAMES_RE, _NAME_SHELF = _compile(_NAMES)
_HINTS_RE, _HINT_SHELF = _compile(_HINTS)
_DECISIVE_RE, _DECISIVE_SHELF = _compile(_DECISIVE)
_AMBIGUOUS = {_stems(w) for w in _STORE_DECIDES.split(",")}
_ONLY = {store: shelf for shelf, stores in _SINGLE_SHELF_STORES.items() for store in stores.split()}
_DEFAULT = {store: shelf for shelf, stores in _STORE_SHELF.items() for store in stores.split()}
_GALAXY_WATCH_RE = re.compile(r"\bgalaxy watch\d")
_GALAXY_PHONE_RE = re.compile(r"\bgalaxy (?:[asmz]\d+\w*|z (?:flip|fold)\w*|not)\b")
# "17T Negro 12GB RAM 512GB ROM" y "HP 15-DB1022 / 12 GB RAM / 512 GB SSD": equipos descritos por sus partes
_PARTS = {_stems(w) for w in ("ssd", "ryzen", "procesador", "rtx", "geforce", "radeon", "memoria ram", "procesador intel", "oled")}
_PHONE_SPECS_RE = re.compile(r"\b\d+ ?gb (?:de )?ram \d+ ?(?:gb|tb)\b(?!.*\bssd\b)|\b\d+ ?gb \d+ ?gb ram\b(?!.*\bssd\b)|\bram\b.*\brom\b")
_LAPTOP_SPECS_RE = re.compile(r"\bram\b.*\bssd\b|\bssd\b.*\bram\b|\bacer aspir\b|\b(?:core i\d|ultra \d|ryzen \d)\b.*\b\d+ ?gb\b.*\b\d+ ?(?:gb|tb)\b")
_MUSIC_RE = re.compile(r"\b(?:cd|dvd|blu ray)$")   # "50 Cent - Best Of 50 Cent | Cd"
# "Silent Hill - PS5" es un juego; "Sony PlayStation 5 Slim", una consola
_GAME_PLATFORMS = {_stems(w) for w in ("ps5", "ps4", "xbox", "playstation", "nintendo switch")}
_CONSOLE_RE = re.compile(r"^(?:sony |microsoft |nintendo |pack |bundle )*$|\bconsola\b")


def store_shelf(store_id: str) -> str:
    """El rubro de una tienda especializada, o '' si vende de todo."""
    store = (store_id or "").lower()
    return _ONLY.get(store) or _DEFAULT.get(store, "")


def shelf_category(title: str, store_id: str = "") -> str:
    """Rubro de la página para una oferta; 'otros' solo si ni el título ni la tienda dicen qué es."""
    store = (store_id or "").lower()
    if store in _ONLY:
        return _ONLY[store]
    text = _stems(title)
    if _MUSIC_RE.search(text):
        return "libros"
    decisive = _DECISIVE_RE.search(text)
    if decisive:
        return _DECISIVE_SHELF[decisive.group(1)]
    if _GALAXY_WATCH_RE.search(text) and "correa" not in text:
        return "smartwatch"
    match = _NAMES_RE.search(text)
    phone = _GALAXY_PHONE_RE.search(text)
    if phone and (not match or phone.start() < match.start()):
        return "smartphones"
    if match:
        word = match.group(1)
        if word in _AMBIGUOUS and _DEFAULT.get(store, "tecnologia") not in ("tecnologia", "alimentos"):
            return _DEFAULT[store]
        if word in _GAME_PLATFORMS and not _CONSOLE_RE.search(text[:match.start()]) and "consola" not in text:
            return "gaming"
        if word in _PARTS and match.start() > 0 and _LAPTOP_SPECS_RE.search(text):
            return "notebooks"
        return _NAME_SHELF[word]
    if _LAPTOP_SPECS_RE.search(text):
        return "notebooks"
    if _PHONE_SPECS_RE.search(text):
        return "smartphones"
    if store in _DEFAULT:
        return _DEFAULT[store]
    hint = _HINTS_RE.search(text)
    return _HINT_SHELF[hint.group(1)] if hint else OTHER_CATEGORY
